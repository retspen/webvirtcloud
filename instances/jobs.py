"""Jobs of the instances app (operations framework, spec section 5)."""

import math
import os
import re
import time
from uuid import uuid4

from django.db import transaction
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.template.loader import render_to_string
from django.utils.translation import gettext_noop
from django.utils.translation import gettext_noop as _
from libvirt import (VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE, VIR_DOMAIN_JOB_NONE, VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL,
                     VIR_DOMAIN_RUNNING, VIR_DOMAIN_SHUTOFF, VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA, VIR_DOMAIN_UNDEFINE_KEEP_NVRAM, VIR_DOMAIN_UNDEFINE_MANAGED_SAVE,
                     VIR_DOMAIN_UNDEFINE_NVRAM, VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA, VIR_DOMAIN_XML_INACTIVE,
                     VIR_ERR_NO_DOMAIN, VIR_ERR_NO_STORAGE_VOL, libvirtError)
from lxml import etree
from vrtManager import util
from vrtManager.connection import NVRAM_DIR, wvmConnect
from vrtManager.create import cpu_choices, wvmCreate
from vrtManager.instance import HOST_DEVICES, check_snapshot_name, wvmInstance, wvmInstances
from vrtManager.nodedevs import check_hostdevs
from vrtManager.storage import FILE_POOL_TYPES

from accounts.models import UserInstance, UserSSHKey
from appsettings.settings import app_settings
from computes.models import Compute
from instances import addresses, utils
from instances.models import Instance
from instances.states import state_reason
from logs.audit import write
from operations import alerts, claims
from operations.utils import REPORTED, safe_text, say
from operations.jobs import Cancelled, Kind, Outcome, Plan, register, register_periodic
from operations.models import Claim, Operation


def _authorized(user, pk):
    """The instance views' rule: change access and the snapshot permission."""
    from instances.views import get_instance

    if user is None or not user.is_active:
        raise PermissionDenied
    instance = get_instance(user, pk, perm_type="change")
    if not user.has_perm("instances.snapshot_instances"):
        raise PermissionDenied
    return instance


def _proxy(instance):
    c = instance.compute
    return wvmInstance(c.hostname, c.login, c.password, c.type, instance.name, uuid=instance.uuid)


def _instance(pk):
    return Instance.objects.select_related("compute").get(pk=pk)


def _vm_plan(params):
    """A job on one VM: the VM exclusive, its compute shared."""
    instance = _instance(params["instance"])
    return Plan(
        claims={claims.compute_key(instance.compute_id): Claim.SHARED,
                claims.instance_key(instance.uuid): Claim.EXCLUSIVE},
        resource=claims.instance_key(instance.uuid),
        label=f"{instance.compute.name}/{instance.name}",
        intent={"compute": instance.compute_id, "uuid": instance.uuid},
    )


MOVED = _("The VM moved to another compute after the job was queued")


def unprotected(instance):
    """instance, unless it is protected: not deleted nor restored over."""
    if instance.protected:
        raise util.OperationError(_("%(vm)s is protected: a superuser turns its protection off on its Settings tab "
                                    "first"), vm=instance.name)
    return instance


def _checked_proxy(op):
    """In the worker: the user may still change the VM, and it did not move."""
    instance = _authorized(op.user, op.params["instance"])
    if instance.compute_id != op.intent["compute"]:
        raise util.OperationError(MOVED)
    return _proxy(instance)


def _recovery_proxy(op):
    """The VM for recovery; None when it left the compute the job ran on."""
    instance = Instance.objects.select_related("compute").filter(pk=op.params["instance"]).first()
    if instance is None or instance.compute_id != op.intent.get("compute"):
        return None
    try:
        return _proxy(instance)
    except libvirtError as err:
        if err.get_error_code() == VIR_ERR_NO_DOMAIN:
            return None
        raise  # unreachable: recovery waits and retries


def _libvirt_busy(dom):
    """libvirt still runs a job on the VM that the worker no longer waits for."""
    return dom.isActive() and dom.jobInfo()[0] != VIR_DOMAIN_JOB_NONE


def _active(op):
    """The job has not ended: a cancel hook still acts for it."""
    return Operation.objects.filter(pk=op.pk, state__in=Operation.ACTIVE).exists()


def _log(op, state, action, vm=None):
    """The job's row: "VM <name>: <action>", the end state added unless it succeeded."""
    compute, _sep, label_vm = op.resource_label.rpartition("/")  # a VM name has no "/"
    vm = vm or label_vm
    message = f"VM {vm}: {action}"
    return compute, vm, op.intent["uuid"], message if state == Operation.SUCCEEDED else f"{message} ({state})"


def _snapshot_free_space():
    """The free space each storage pool keeps for a snapshot, from the
    Settings page; an invalid value leaves the backend's default."""
    values = {}
    for key, argument in (("SNAPSHOT_FREE_SPACE_PERCENT", "free_percent"), ("SNAPSHOT_FREE_SPACE_MIN_GIB", "free_min_gib")):
        try:
            value = float(getattr(app_settings, key))
        except (AttributeError, TypeError, ValueError):
            continue
        if math.isfinite(value) and value >= 0:
            values[argument] = value
    return values


CLONE_POST_KEY_RE = re.compile(r"^(clone-net-mac-\d+|disk-[a-z0-9]+|meta-[a-z0-9]+)$")
CLONE_FIELDS = ("name", "clone-title", "clone-description", "clone-vcpu", "clone-memory", "clone-start")


def clone_data(user, instance, fields):
    """The clone's settings from the form fields and the source as it is now,
    and what it adds to the user's quota; OperationError with the reason when
    it cannot be made."""
    from instances.views import VOLUME_NAME_RE

    data = dict()
    data["name"] = fields.get("name", "").strip()
    data["clone-title"] = fields.get("clone-title", "").strip()
    data["clone-description"] = fields.get("clone-description", "").strip()

    # the clone copies the persistent definition, with the size the form gives
    charged = {}
    for key, source, refusal in (("vcpu", instance.config_vcpu, _("Enter a whole number of vCPUs for the clone")),
                                 ("memory", instance.config_memory,
                                  _("Enter a whole number of memory (MiB) for the clone"))):
        value = fields.get(f"clone-{key}") or str(source)
        if not value.isdecimal() or int(value) < 1:
            raise util.OperationError(refusal)
        # None: as the VM, nothing to change after the copy
        data[key] = int(value) if int(value) != source else None
        # the larger: a resize that fails after the copy leaves the clone at the VM's size
        charged[key] = max(int(value), source)
    data["start"] = fields.get("clone-start") == "true"
    quota = {"cpus": charged["vcpu"], "memory": charged["memory"], "disk": utils.disk_gib(instance.config_disks)}
    quota_msg = utils.check_user_quota(user, 1, quota["cpus"], quota["memory"], quota["disk"])

    data["disk_owner_uid"] = int(app_settings.INSTANCE_VOLUME_DEFAULT_OWNER_UID)
    data["disk_owner_gid"] = int(app_settings.INSTANCE_VOLUME_DEFAULT_OWNER_GID)

    # Only superusers may choose disk names and MAC addresses; the form only
    # shows those fields to them.
    if user.is_superuser:
        for key, value in fields.items():
            if CLONE_POST_KEY_RE.fullmatch(key):
                data[key] = value.strip()

    # A user who is not a superuser clones to a free name the form offers, or,
    # with automatic names, to the first one; a superuser to any name.
    free_names = utils.get_clone_free_names()
    auto_name = app_settings.CLONE_INSTANCE_AUTO_NAME == "True"
    if not user.is_superuser and not auto_name and data["name"] not in free_names:
        raise util.OperationError(_("Choose the clone's name from the list of free names"))
    if auto_name and (not data["name"] or not user.is_superuser):
        data["name"] = free_names[0]
        for disk in instance.config_disks:
            data[f"disk-{disk['dev']}"] = utils.get_clone_disk_name(disk, instance.name, data["name"])

    if not user.is_superuser:
        for disk in instance.config_disks:
            data[f"disk-{disk['dev']}"] = utils.get_clone_disk_name(disk, instance.name, data["name"])
        for num in range(len(instance.config_networks)):
            key = f"clone-net-mac-{num}"
            if not data.get(key):
                data[key] = (utils.get_dhcp_mac_address(data["name"]) if num == 0 else "") or utils.get_random_mac_address()

    check_instance = Instance.objects.filter(name=data["name"])
    invalid_macs = [
        value for key, value in data.items()
        if key.startswith("clone-net-mac-") and not utils.MAC_ADDRESS_RE.fullmatch(value)
    ]
    invalid_disks = [
        value for key, value in data.items()
        # None: a disk without a volume, which clone_instance does not copy.
        if key.startswith("disk-") and value is not None and not VOLUME_NAME_RE.fullmatch(value)
    ]

    if not user.is_superuser and quota_msg == utils.QUOTA_UNVERIFIED:
        raise util.OperationError(utils.QUOTA_UNVERIFIED_TEXT)
    if not user.is_superuser and quota_msg:
        raise util.OperationError(_("%(quota)s: cannot create '%(clone_name)s'."),
                                  quota=utils.quota_message(quota_msg), clone_name=data["name"])
    if check_instance:
        raise util.OperationError(_("Instance '%(clone_name)s' already exists!"), clone_name=data["name"])
    if len(data["name"]) > 64:  # as a new VM's: the panel's records hold 255
        raise util.OperationError(_("Instance name '%(clone_name)s' is longer than 64 characters"),
                                  clone_name=data["name"])
    if not re.match(r"^[a-zA-Z0-9-]+$", data["name"]):
        raise util.OperationError(_("Instance name '%(clone_name)s' contains invalid characters!"),
                                  clone_name=data["name"])
    if invalid_macs:
        raise util.OperationError(_("Instance MAC '%(clone_mac)s' invalid format!"), clone_mac=", ".join(invalid_macs))
    # two NICs of one address on a network take each other's traffic
    taken = {net["mac"].lower() for net in instance.config_networks}
    for key, value in data.items():
        if key.startswith("clone-net-mac-"):
            mac = value.lower() if ":" in value else ":".join(value[i:i + 2] for i in range(0, 12, 2)).lower()
            if mac in taken:
                raise util.OperationError(_("MAC address %(mac)s is the VM's or another NIC's of the clone"), mac=mac)
            taken.add(mac)
    if invalid_disks:
        raise util.OperationError(_("Disk name '%(disk_name)s' contains invalid characters!"),
                                  disk_name=", ".join(str(v) for v in invalid_disks))
    return data, quota


def _finish_clone(op, clone, warning):
    """The clone, defined but not recorded yet (the quota counts the job, at the
    size it charged, until then): the size the form gave, and started if
    asked. It is made either way: a step that fails is a warning of the job."""
    c = Compute.objects.get(pk=op.intent["compute"])
    proxy = wvmInstance(c.hostname, c.login, c.password, c.type, op.intent["name"], uuid=op.intent["uuid"])
    notes = list(warning)
    try:
        if clone.get("vcpu"):
            proxy.resize_cpu(str(clone["vcpu"]), str(clone["vcpu"]))
        if clone.get("memory"):
            proxy.resize_mem(clone["memory"], clone["memory"])
        if clone.get("start"):
            c.refuse_start()  # put in maintenance while the disks were copied: the clone stays off
            proxy.start()
    except libvirtError as err:
        notes += say(_("The clone is made, but not as asked: %(error)s"), error=err)
        write(op.username, c.name, op.intent["name"], f"VM {op.intent['name']}: resize or start the clone: "
              f"{safe_text(err)}", False, op.client_ip, op.intent["uuid"])
    return {"warning": notes} if notes else {}


def _recovered_clone(op):
    """A clone defined before the worker stopped: given the size asked and
    started if asked, unless it runs, as starting is the last step."""
    if _domain(op.intent["compute"], op.intent["uuid"]).state()[0] != VIR_DOMAIN_SHUTOFF:
        return {}
    return _finish_clone(op, op.intent["clone"], [])


def _remove_clone_nvram(op):
    """The copy of the VM's UEFI variables a shut-off clone made just before
    it defines the clone (define_clone), left by a worker that stopped
    between the two: the clone was not defined, and no VM has it."""
    if not (path := op.intent.get("nvram_copy")):
        return
    c = Compute.objects.get(pk=op.intent["compute"])
    host = wvmInstances(c.hostname, c.login, c.password, c.type)
    try:
        if os.path.dirname(path) == NVRAM_DIR:  # a volume only of a pool there, which may be none
            host.delete_nvram(os.path.basename(path))
        else:
            host.wvm.storageVolLookupByPath(path).delete(0)
    except libvirtError as err:
        if err.get_error_code() != VIR_ERR_NO_STORAGE_VOL:
            raise  # unreachable: recovery waits and retries


def _clone_made(op, result):
    """Records the clone; the job's result, with the clone's page, which the
    job panel opens: the page the job ran from is the VM cloned."""
    record_vm(op, owner=True)
    return {**result, "open": _clone_page(op)}


def _clone_page(op):
    clone = Instance.objects.get(compute_id=op.intent["compute"], uuid=op.intent["uuid"])
    return reverse("instances:instance", args=[clone.pk])


def vm_claims(compute, name):
    """A job that adds a VM: other VMs stay usable; the VM list reconcile waits."""
    return {claims.compute_key(compute.pk): Claim.SHARED, claims.reconcile_key(compute.pk): Claim.EXCLUSIVE,
            claims.name_key(name): Claim.EXCLUSIVE}


def record_vm(op, owner):
    """The panel's records of the new VM, as the synchronous views wrote them;
    together, as the quota then counts the VM instead of its clone job."""
    with transaction.atomic():
        vm = Instance.objects.get_or_create(compute_id=op.intent["compute"], uuid=op.intent["uuid"],
                                            defaults={"name": op.intent["name"]})[0]
        if owner and op.user_id:
            UserInstance.objects.get_or_create(instance=vm, user_id=op.user_id,
                                               defaults={"is_delete": True, "is_change": True, "is_vnc": True})


def vm_outcome(op, owner, volumes, pools=None):
    """The VM is defined last: if it exists, the job succeeded. If it does not and
    none of its planned volumes exists either, the job failed and changed nothing.
    The volumes are looked for in the pools named, else in every running pool."""
    c = Compute.objects.get(pk=op.intent["compute"])
    conn = wvmConnect(c.hostname, c.login, c.password, c.type).wvm
    try:
        conn.lookupByUUIDString(op.intent["uuid"])
    except libvirtError as err:
        if err.get_error_code() != VIR_ERR_NO_DOMAIN:
            raise  # unreachable: recovery waits and retries
        held = set()
        # a pool named that is not running cannot be listed: recovery waits for it
        for pool in (conn.listAllStoragePools(VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE) if pools is None
                     else [conn.storagePoolLookupByName(name) for name in pools]):
            held.update(pool.listVolumes())
        left = sorted(held & set(volumes))
        if not left:
            return Outcome(Operation.FAILED, error=say(_("The VM was not defined and no volume of it was left.")))
        return Outcome(Operation.UNCERTAIN, error=say(
            _("The VM was not defined; check these volumes, then resolve this job: %(volumes)s"), volumes=", ".join(left)))
    record_vm(op, owner)
    return Outcome(Operation.SUCCEEDED)


def _clonable(user, pk):
    from instances.views import _clone_source

    if user is None or not user.has_perm("instances.clone_instances"):
        raise PermissionDenied
    return _clone_source(user, pk)


def _merged(jobs):
    """(done, total) bytes of the snapshot's block jobs."""
    return sum(j["cur"] for j in jobs), sum(j["end"] for j in jobs)


@register
class DeleteExternalSnapshot(Kind):
    name = "snapshot.delete"
    label = gettext_noop("Delete snapshot")
    time_limit = 6 * 3600  # a merge cannot be stopped: over time is only noted
    progress_bytes = True  # libvirt block job cur/end

    def normalize(self, raw):
        return {"instance": int(raw["instance"]), "name": str(raw.get("name", ""))}

    def validate(self, user, params):
        instance = _authorized(user, params["instance"])
        if params["name"] not in _proxy(instance).instance.snapshotListNames(VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL):
            raise util.OperationError(_("The VM has no external snapshot named %(name)s"), name=params["name"])

    def plan(self, user, params):
        return _vm_plan(params)

    def precheck(self, op, ctx):
        proxy = _checked_proxy(op)
        proxy._snapshot(op.params["name"], external=True)
        proxy._check_snapshot_state()

    def run(self, op, ctx):
        proxy = _proxy(_instance(op.params["instance"]))
        ctx.record_intent(before=proxy.snapshot_files_state())
        ctx.set_phase(gettext_noop("Merging the snapshot"))
        return {"left_behind": proxy.delete_external_snapshot(op.params["name"])}

    def progress(self, op):
        jobs = _proxy(_instance(op.params["instance"])).get_snapshot_jobs()
        return _merged(jobs) if jobs else None

    def reconcile(self, op):
        instance = Instance.objects.select_related("compute").filter(pk=op.params["instance"]).first()
        if instance is None or instance.compute_id != op.intent.get("compute"):
            return Outcome(Operation.UNCERTAIN, error=say(GONE))
        try:
            proxy = _proxy(instance)
            listed = op.params["name"] in proxy.instance.snapshotListNames(VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL)
            jobs = proxy.get_snapshot_jobs()
        except util.ConnectionFailed:
            raise  # unreachable: recovery waits and retries
        except libvirtError as err:  # OperationError is a libvirtError too
            if err.get_error_code() == VIR_ERR_NO_DOMAIN:
                return Outcome(Operation.UNCERTAIN, error=say(_("The VM is no longer on its compute")))
            raise
        if jobs:
            return Outcome(Operation.RUNNING, phase=gettext_noop("libvirt is still merging the snapshot"),
                           stalled=all(j["cur"] == j["end"] for j in jobs),
                           progress=_merged(jobs))
        if not listed:
            before = op.intent.get("before")  # recorded with effects_started; absent only if run never began
            left = proxy.left_behind_since(before) if before else []
            return Outcome(Operation.SUCCEEDED, result={"left_behind": left})
        return Outcome(Operation.UNCERTAIN, error=say(_(
            "The snapshot is still listed and no merge runs. It cannot be told whether the disks changed; "
            "check the VM before deleting the snapshot again or reverting to it.")))

    def log_entry(self, op, state):
        return _log(op, state, f"delete external snapshot {op.params['name']}")


GONE = _("The VM is no longer on the compute the job ran on")


@register
class CreateSnapshot(Kind):
    name = "snapshot.create"
    label = gettext_noop("Take snapshot")
    time_limit = 6 * 3600  # a snapshot cannot be stopped: over time is only noted

    def normalize(self, raw):
        return {"instance": int(raw["instance"]), "name": str(raw.get("name", "")),
                "description": str(raw.get("description", "")), "external": bool(raw.get("external")),
                "memory": bool(raw.get("memory")), "quiesce": bool(raw.get("quiesce"))}

    def validate(self, user, params):
        check_snapshot_name(params["name"])
        proxy = _proxy(_authorized(user, params["instance"]))
        if params["external"]:  # what it reads before taking one, refused before it is queued
            proxy.check_external_snapshot(params["name"])
        # recovery counts a listed snapshot as taken by the job
        elif params["name"] in proxy.instance.snapshotListNames(0):
            raise util.OperationError(_("A snapshot named %(name)s already exists"), name=params["name"])

    def plan(self, user, params):
        return _vm_plan(params)

    def precheck(self, op, ctx):
        # a snapshot taken outside the panel since the job was queued may have
        # the name, and recovery would count it as this job's
        if op.params["name"] in _checked_proxy(op).instance.snapshotListNames(0):
            raise util.OperationError(_("A snapshot named %(name)s already exists"), name=op.params["name"])

    def run(self, op, ctx):
        p = op.params
        proxy = _proxy(_instance(p["instance"]))
        ctx.record_intent()
        ctx.set_phase(gettext_noop("Taking the snapshot"))
        if p["external"]:
            proxy.create_external_snapshot(p["name"], p["description"], p["memory"], p["quiesce"],
                                           **_snapshot_free_space())
        else:
            proxy.create_snapshot(p["name"], p["description"])
        return {}

    def reconcile(self, op):
        proxy = _recovery_proxy(op)
        if proxy is None:
            return Outcome(Operation.UNCERTAIN, error=say(GONE))
        if _libvirt_busy(proxy.instance):
            return Outcome(Operation.RUNNING, phase=gettext_noop("libvirt is still taking the snapshot"))
        if op.params["name"] in proxy.instance.snapshotListNames(0):
            return Outcome(Operation.SUCCEEDED)
        return Outcome(Operation.FAILED, error=say(_("The snapshot was not taken")))

    def log_entry(self, op, state):
        kind = "external snapshot" if op.params["external"] else "snapshot"
        return _log(op, state, f"take {kind} {op.params['name']}")


def _current(proxy):
    dom = proxy.instance
    return dom.snapshotCurrent(0).getName() if dom.hasCurrentSnapshot(0) else None


def _snapshot_definitions(proxy, params):
    """The VM's definitions in the snapshot a revert restores (as it runs,
    and as saved), and whether they give it host devices."""
    tree = etree.fromstring(proxy._snapshot(params["name"], params["external"]).getXMLDesc(0))
    definitions = tree.xpath("domain | inactiveDomain")
    return any(definition.xpath(HOST_DEVICES) for definition in definitions), definitions


def _revert_quota(user, instance, proxy, params):
    """A revert gives the VM the vCPUs and memory it had then: what that adds
    to what it has now (running or at its next start) must fit the user's
    quota, as a resize must."""
    if user.is_superuser or instance.is_template:
        return
    sizes = [(d.findtext("vcpu"), d.findtext("memory")) for d in _snapshot_definitions(proxy, params)[1]]
    if not sizes or any(None in size for size in sizes):  # an old snapshot may record only the VM's UUID
        raise util.OperationError(_("Snapshot %(name)s does not record the VM's vCPUs and memory: "
                                    "the quota cannot be checked."), name=params["name"])
    with proxy.cached_reads():
        cpus = max(int(vcpu) for vcpu, _memory in sizes) - max(proxy.get_vcpu(), proxy.get_vcpu(config=True))
        memory = (max(int(memory) // 1024 for _vcpu, memory in sizes)
                  - max(proxy.get_memory(), proxy.get_memory(config=True)))
    quota = utils.check_user_quota(user, 0, cpus, memory, 0)
    if quota == utils.QUOTA_UNVERIFIED:
        raise util.OperationError(utils.QUOTA_UNVERIFIED_TEXT)
    if quota:
        raise util.OperationError(_("%(quota)s: cannot revert to snapshot %(name)s."),
                                  quota=utils.quota_message(quota), name=params["name"])


def _revert_start(instance, proxy, params):
    """A revert to a snapshot of the VM running or paused (with its memory)
    starts a shut-off VM, and one of it running resumes a paused VM: not on
    a host in maintenance (Compute.refuse_start). A disk-only one
    ("disk-snapshot") keeps the VM as it is."""
    snapshot = proxy._snapshot(params["name"], params["external"])
    state = util.get_xml_path(snapshot.getXMLDesc(0), "/domainsnapshot/state")
    status = proxy.get_status()
    if status == 5 and state in ("running", "paused") or status == 3 and state == "running":
        instance.compute.refuse_start()


@register
class RevertSnapshot(Kind):
    name = "snapshot.revert"
    label = gettext_noop("Revert snapshot")
    time_limit = 6 * 3600  # a revert cannot be stopped: over time is only noted

    def normalize(self, raw):
        return {"instance": int(raw["instance"]), "name": str(raw.get("name", "")),
                "external": bool(raw.get("external"))}

    def validate(self, user, params):
        instance = _authorized(user, params["instance"])
        proxy = _proxy(instance)
        _revert_start(instance, proxy, params)
        _revert_quota(user, instance, proxy, params)

    def plan(self, user, params):
        plan = _vm_plan(params)
        instance = _instance(params["instance"])
        # a revert that gives the VM host devices holds the whole compute: no other VM takes them meanwhile
        if _snapshot_definitions(_proxy(instance), params)[0]:
            plan.claims[claims.compute_key(plan.intent["compute"])] = Claim.EXCLUSIVE
        # the user's quota until it ends: the worker's check and the revert are one step to other
        # increases (a resize, another revert), as a resize's check and change are
        if not user.is_superuser and not instance.is_template:
            plan.claims[claims.quota_key(user.pk)] = Claim.EXCLUSIVE
        return plan

    def precheck(self, op, ctx):
        proxy = _checked_proxy(op)
        if op.params["external"]:
            proxy.check_external_revert(op.params["name"])
        else:
            proxy.check_internal_revert()
        instance = _instance(op.params["instance"])
        _revert_start(instance, proxy, op.params)  # put in maintenance meanwhile, or the VM shut off
        # again: a resize while it was queued may have used the quota
        _revert_quota(op.user, instance, proxy, op.params)
        # a revert gives the VM the host devices it had then: not one given since to another VM
        has_hostdevs, definitions = _snapshot_definitions(proxy, op.params)
        if has_hostdevs:
            check_hostdevs(proxy, proxy.instance.name(), definitions, restore=True)

    def run(self, op, ctx):
        proxy = _proxy(_instance(op.params["instance"]))
        ctx.record_intent(was_current=_current(proxy))
        ctx.set_phase(gettext_noop("Reverting the VM"))
        if op.params["external"]:
            return {"left_behind": proxy.revert_external_snapshot(op.params["name"])}
        proxy.snapshot_revert(op.params["name"])
        return {}

    def reconcile(self, op):
        proxy = _recovery_proxy(op)
        if proxy is None:
            return Outcome(Operation.UNCERTAIN, error=say(GONE))
        if _libvirt_busy(proxy.instance):
            return Outcome(Operation.RUNNING, phase=gettext_noop("libvirt is still reverting the VM"))
        if _current(proxy) == op.params["name"] != op.intent.get("was_current"):
            return Outcome(Operation.SUCCEEDED)
        return Outcome(Operation.UNCERTAIN, error=say(_(
            "It cannot be told whether the VM was reverted; check it, then revert again or resolve this job.")))

    def log_entry(self, op, state):
        kind = "external snapshot" if op.params["external"] else "snapshot"
        return _log(op, state, f"revert to {kind} {op.params['name']}")


def _delete_created(proxy, op):
    """The volumes this job made; nothing else."""
    for entry in op.intent.get("created", []):
        try:
            proxy.get_volume_by_path(entry["path"]).delete(0)
        except libvirtError as err:
            if err.get_error_code() != VIR_ERR_NO_STORAGE_VOL:
                raise


CLONE_STATE_REFUSED = _("The VM must be running, paused or shut off to be cloned")
THAW_FAILED = _("The guest's file systems could not be thawed (%(error)s); thaw them with: virsh domfsthaw %(vm)s")
PAUSED_FROZEN = _("%(vm)s is paused and its file systems may still be frozen: resume it, then thaw them with: "
                  "virsh domfsthaw %(vm)s")


def _check_clone_state(proxy, data):
    """A shut-off VM is copied as it is, into names its pools do not have; a
    running or paused one only when a live clone can work; other states are
    refused."""
    status = proxy.get_status()
    if status in (1, 3):
        proxy.live_clone_targets(data, **_snapshot_free_space())
    elif status == 5:
        proxy.check_clone_volumes(data)
    else:
        raise util.OperationError(CLONE_STATE_REFUSED)


@register
class CloneInstance(Kind):
    """A shut-off VM is copied volume by volume; a running or paused one with
    libvirt's push backup, which copies its disks from one instant."""

    name = "instance.clone"
    label = gettext_noop("Clone VM")
    cancellable = True  # libvirt aborts a live copy; a shut-off copy runs to its end
    progress_bytes = True  # libvirt backup job disk_processed/disk_total

    def normalize(self, raw):
        fields = {k: str(v) for k, v in raw.items() if k in CLONE_FIELDS or CLONE_POST_KEY_RE.fullmatch(k)}
        return {"instance": int(raw["instance"]), "fields": fields}

    def plan(self, user, params):
        instance = _clonable(user, params["instance"])
        instance.compute.refuse_new_vms()  # the clone is made on the VM's host
        # the source once a request: a running VM's NICs read its guest agent, which may take its whole timeout
        with instance.proxy.cached_reads():
            data, quota = clone_data(user, instance, params["fields"])
        keys = vm_claims(instance.compute, data["name"])
        # the VM's definition is read again when the clone is defined
        keys[claims.instance_key(instance.uuid)] = Claim.EXCLUSIVE
        for disk in instance.config_disks:
            if name := data.get(f"disk-{disk['dev']}"):
                keys[claims.volume_key(instance.compute_id, disk["storage"], name)] = Claim.EXCLUSIVE
        _check_clone_state(instance.proxy, data)
        return Plan(claims=keys, resource=claims.instance_key(instance.uuid),
                    label=f"{instance.compute.name}/{instance.name}",
                    intent={"compute": instance.compute_id, "uuid": str(uuid4()), "name": data["name"],
                            "clone": data, "quota": quota})

    def precheck(self, op, ctx):
        instance = _clonable(op.user, op.params["instance"])
        if instance.compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)
        instance.compute.refuse_new_vms()
        # a VM found on a host since the job was queued may have taken the name
        if Instance.objects.filter(name=op.intent["name"]).exists():
            raise util.OperationError(_("Instance '%(clone_name)s' already exists!"), clone_name=op.intent["name"])
        _check_clone_state(instance.proxy, op.intent["clone"])

    def run(self, op, ctx):
        instance = _instance(op.params["instance"])
        proxy = instance.proxy
        clone, uuid = op.intent["clone"], op.intent["uuid"]
        status = proxy.get_status()
        if status == 5:
            ctx.record_intent(live=False)
            ctx.set_phase(gettext_noop("Copying disks"))
            proxy.clone_instance(clone, uuid, on_nvram=lambda path: ctx.record_intent(nvram_copy=path))
            return _clone_made(op, _finish_clone(op, clone, ""))
        if status not in (1, 3):
            raise util.OperationError(CLONE_STATE_REFUSED)
        targets = proxy.live_clone_targets(clone, **_snapshot_free_space())
        ctx.record_intent(live=True, targets=targets)
        ctx.set_phase(gettext_noop("Copying disks"))

        copies = []  # the targets at the paths libvirt gave their volumes
        for t in targets:
            ctx.record_intent(planned=[*op.intent.get("planned", []), {"dev": t["dev"], "path": t["path"]}])
            path = proxy.create_clone_target(t, clone["disk_owner_uid"], clone["disk_owner_gid"])
            ctx.record_intent(created=[*op.intent.get("created", []), {"dev": t["dev"], "path": path}])
            copies.append({**t, "path": path})

        # a completed result libvirt still holds is of an earlier job; after
        # copy_started, one can only be of this job's backup
        proxy.discard_backup_result()
        ctx.record_intent(copy_started=True)
        op.refresh_from_db(fields=["cancel_requested"])
        if op.cancel_requested:
            _delete_created(proxy, op)
            raise Cancelled

        freeze = status == 1 and proxy.is_agent_ready()
        thaw_error = None
        try:
            try:
                if freeze:
                    ctx.record_intent(frozen=True)
                    proxy.fs_freeze()
                proxy.begin_clone_backup(copies)
            finally:
                if freeze:
                    try:
                        proxy.fs_thaw()
                    except libvirtError as err:  # frozen stays recorded: recovery thaws again
                        thaw_error = err
                    else:
                        ctx.record_intent(frozen=False)
        except libvirtError as err:
            # no backup of ours runs: the copy failed (if this read fails, recovery decides)
            if proxy.backup_targets() != {c["path"] for c in copies}:
                ctx.record_intent(copy_result=[False, safe_text(err)])
            raise
        op.refresh_from_db(fields=["cancel_requested"])
        if op.cancel_requested:  # the cancel hook may have run before the backup began
            try:
                self.cancel(op)
            except libvirtError:
                pass  # the hook aborted it, or it ended: its result tells

        while proxy.backup_progress() is not None:
            time.sleep(2)
        result = proxy.backup_result()
        # libvirt's error text, like every stored text, without secrets
        ctx.record_intent(copy_result=[result[0], safe_text(result[1] or "")] if result else None)
        if result is None:
            raise util.OperationError(_("libvirt has no result of the copy"))  # recovery decides
        success, errmsg = result
        if success:
            proxy.define_clone(clone, uuid, {c["dev"]: c["path"] for c in copies})
            thawed = say(THAW_FAILED, error=thaw_error, vm=instance.name) if thaw_error else []
            return _clone_made(op, _finish_clone(op, clone, thawed))
        _delete_created(proxy, op)
        op.refresh_from_db(fields=["cancel_requested"])
        if op.cancel_requested:
            raise Cancelled
        if thaw_error:
            raise util.OperationError(_("The copy failed: %(error)s. The guest's file systems could not be thawed "
                                        "(%(thaw)s); thaw them with: virsh domfsthaw %(vm)s"),
                                      error=errmsg or "", thaw=thaw_error, vm=instance.name)
        raise util.OperationError(errmsg or _("The copy failed"))

    def progress(self, op):
        return _proxy(_instance(op.params["instance"])).backup_progress() if op.intent.get("live") else None

    def cancel(self, op):
        # a shut-off copy, or a live one not started yet (run checks the request first)
        if not op.intent.get("live"):
            return
        proxy = _proxy(_instance(op.params["instance"]))
        created = {c["path"] for c in op.intent.get("created", [])}
        if created and proxy.backup_targets() == created:
            proxy.abort_backup()

    def reconcile(self, op):
        if not op.intent.get("live"):
            disks = [v for k, v in op.intent["clone"].items() if k.startswith("disk-") and v]
            outcome = vm_outcome(op, owner=True, volumes=disks)
            if outcome.state == Operation.SUCCEEDED:
                outcome.result = {**outcome.result, **_recovered_clone(op), "open": _clone_page(op)}
            else:
                _remove_clone_nvram(op)
            return outcome
        proxy = _recovery_proxy(op)
        if proxy is None:
            created = ", ".join(c["path"] for c in op.intent.get("created", []))
            return Outcome(Operation.UNCERTAIN, error=say(_(
                "The VM is no longer on the compute the job ran on; check these volumes, then resolve this job: "
                "%(volumes)s"), volumes=created))
        thawed, vm = [], op.resource_label.rpartition("/")[2]
        status = proxy.get_status()
        if op.intent.get("frozen") and status == 1:
            try:
                proxy.fs_thaw()
            except libvirtError as err:
                thawed = say(THAW_FAILED, error=err, vm=vm)
        elif op.intent.get("frozen") and status == 3:  # libvirt thaws no paused guest
            thawed = say(PAUSED_FROZEN, vm=vm)
        outcome = self._live_outcome(proxy, op)
        if thawed and outcome.state == Operation.SUCCEEDED:  # a warning of the clone, as when the job made it
            outcome.result["warning"] = [*outcome.result.get("warning", []), *thawed]
        else:
            outcome.error += thawed
        return outcome

    def _live_outcome(self, proxy, op):
        """The spec's recovery table: a defined clone first, then a volume
        still being created, since it comes before the copy."""
        if _domain(op.intent["compute"], op.intent["uuid"]) is not None:
            return Outcome(Operation.SUCCEEDED, result=_clone_made(op, _recovered_clone(op)))
        created = op.intent.get("created", [])
        paths = [c["path"] for c in created]
        ended = Operation.CANCELLED if op.cancel_requested else Operation.FAILED
        done = {c["dev"] for c in created}
        planned = {p["dev"] for p in op.intent.get("planned", [])}
        for t in op.intent.get("targets", []):
            if t["dev"] not in planned or t["dev"] in done:
                continue
            try:
                proxy.wvm.storagePoolLookupByName(t["pool"]).storageVolLookupByName(t["name"])
            except libvirtError as err:
                if err.get_error_code() != VIR_ERR_NO_STORAGE_VOL:
                    raise
            else:
                paths.append(t["path"])
        volumes = ", ".join(paths)
        if len(paths) > len(created):
            return Outcome(Operation.UNCERTAIN, error=say(_(
                "A volume of the clone was being created; check these volumes, then resolve this job: %(volumes)s"),
                volumes=volumes))
        if not op.intent.get("copy_started"):
            _delete_created(proxy, op)
            return Outcome(ended, error=say(_("The job stopped before the copy started")))
        # recorded only once this job's backup ended or never started
        result = op.intent.get("copy_result")
        if result is None:
            targets = proxy.backup_targets()
            if targets is not None:
                if targets == set(paths):
                    return Outcome(Operation.RUNNING, phase=gettext_noop("libvirt is still copying the disks"),
                                   progress=proxy.backup_progress())
                return Outcome(Operation.UNCERTAIN, error=say(_(
                    "Another backup runs on the VM; check these volumes, then resolve this job: %(volumes)s"),
                    volumes=volumes))
            result = proxy.backup_result()
        if result is None:
            return Outcome(Operation.UNCERTAIN, error=say(_(
                "libvirt has no result of the copy; check these volumes, then resolve this job: %(volumes)s"),
                volumes=volumes))
        success, errmsg = result
        if not success:
            _delete_created(proxy, op)
            return Outcome(ended, error=say(errmsg or _("The copy failed")))
        try:
            proxy.define_clone(op.intent["clone"], op.intent["uuid"], {c["dev"]: c["path"] for c in created})
        except util.ConnectionFailed:
            raise  # unreachable: recovery waits and retries
        except libvirtError as err:  # it would fail the same way at every retry
            return Outcome(Operation.UNCERTAIN, error=say(_(
                "The disks were copied, but the clone could not be defined: %(error)s; check these volumes, "
                "then resolve this job: %(volumes)s"), error=err, volumes=volumes))
        return Outcome(Operation.SUCCEEDED, result=_clone_made(op, _finish_clone(op, op.intent["clone"], [])))

    def log_entry(self, op, state):
        source = op.resource_label.rpartition("/")[2]
        return _log(op, state, f"clone from {source}", vm=op.intent["name"])



def _seed_pool(data):
    """The pool of a new VM's cloud-init seed: the one of its disk."""
    return data["storage"] or data["images"].split(",")[0].partition("/")[0]


def _disk_names(data):
    """The new disk's pool and the names the disk may have there: on a block
    pool its VM's name, on a file pool with the suffix of its format."""
    if not (data["hdd_size"] or data["template"]):
        return None, []  # existing volumes only
    return data["storage"] or data["template_pool"], [data["name"] + ext for ext in ("", ".img", ".qcow", ".qcow2")]


def _check_disk_name(conn, data):
    """A volume already in the pool is not the new disk's, whatever recovery finds."""
    pool, names = _disk_names(data)
    if names:
        storage = conn.get_storage(pool)
        storage.refresh(0)
        if set(names) & set(storage.listVolumes()):
            raise util.OperationError(_("Image has already exist. Please check volumes or change instance name"))


def _check_networks(conn, data):
    """Each NIC's network and the filter must be the host's: the VM would
    not start."""
    networks = data["networks"].split(",")
    if "" in networks:
        raise util.OperationError(_("Each network card needs a network"))
    for network in sorted(set(networks) - set(conn.get_networks())):
        raise util.OperationError(_("This host has no network %(name)s"), name=network)
    for network in networks:
        conn.check_started(network)
    if data["nwfilter"] and data["nwfilter"] not in conn.get_nwfilters():
        raise util.OperationError(_("This host has no network filter %(name)s"), name=data["nwfilter"])


def _check_macs(conn, data):
    """Two NICs of one MAC on a network reach neither reliably."""
    try:
        macs = {addresses.parse_mac(mac) for mac in utils.nic_macs(data["mac"], data["networks"])}
    except ValueError as err:
        raise util.OperationError(str(err))
    if macs:
        used = set()
        for dom in conn.wvm.listAllDomains():
            used |= addresses.nic_macs(dom.XMLDesc(0))
            if dom.isPersistent():  # a NIC added for the next boot only
                used |= addresses.nic_macs(dom.XMLDesc(VIR_DOMAIN_XML_INACTIVE))
        if used & macs:
            raise util.OperationError(_("MAC address %(mac)s is a NIC's of another VM on this host"),
                                      mac=", ".join(sorted(used & macs)))


def _disk_io(params):
    """The disk I/O of Settings for the new VM's disks, refused with a cache
    libvirt does not take with it, before any disk is made."""
    io_mode = app_settings.INSTANCE_VOLUME_DEFAULT_IO
    if io_mode == "native" and params["cache_mode"] not in ("none", "directsync"):
        raise util.OperationError(_("Disk cache %(cache)s does not go with disk I/O native, which Settings set: "
                                    "choose none or directsync"), cache=params["cache_mode"])
    return io_mode


@register
class CreateInstance(Kind):
    name = "instance.create"
    label = gettext_noop("Create VM")
    time_limit = 12 * 3600  # a copy cannot be stopped: over time is only noted

    def normalize(self, raw):
        # what the API leaves out means what create_instance did by default
        params = {"template": "", "template_pool": "", "images": "", "firmware": "", "net_model": "virtio", "add_cdrom": "sata",
                  "add_input": "default", "meta_prealloc": False, "hdd_size": 0, "cloud_init": False, "tpm": False,
                  "mac": "", "nwfilter": ""}
        params.update({k: v for k, v in raw.items() if k not in ("submission_key", "create", "csrfmiddlewaretoken")})
        params.update(compute=int(raw["compute"]), devices=[list(d) for d in raw.get("devices", [])])
        if params["firmware"] == "UEFI Secure Boot" and "q35" not in params["machine"]:
            params["machine"] = "q35"  # Secure Boot needs SMM, on q35 only
        return params

    def validate(self, user, params):
        from instances.views import CDROM_BUSES

        if not user.is_superuser:
            raise PermissionDenied
        data = params
        c = get_object_or_404(Compute, pk=data["compute"])
        c.refuse_new_vms()
        conn = wvmCreate(c.hostname, c.login, c.password, c.type)
        cdrom_buses = [bus for bus in conn.get_disk_bus_types(data["arch"], data["machine"]) if bus in CDROM_BUSES]
        if data["name"] in conn.get_instances():
            raise util.OperationError(_("A virtual machine with this name already exists"))
        if Instance.objects.filter(name__exact=data["name"]):
            raise util.OperationError(_("There is an instance with same name. Remove it and try again!"))
        sources = [source for source in ("hdd_size", "template", "images") if data[source]]
        if not sources:
            raise util.OperationError(_("First you need to create or select an image"))
        if len(sources) > 1:
            raise util.OperationError(_("Choose one disk source: a new disk, existing volumes or a template"))
        _check_disk_name(conn, data)
        if data["cache_mode"] not in conn.get_cache_modes():
            raise util.OperationError(_("Invalid cache mode"))
        _disk_io(data)
        if data["vcpu_mode"] not in cpu_choices(conn.get_dom_capabilities(data["arch"], data["machine"])):
            raise util.OperationError(_("This host offers no CPU mode or model %(mode)s"), mode=data["vcpu_mode"])
        if data["net_model"] and data["net_model"] not in conn.get_network_models(data["arch"]):
            raise util.OperationError(_("A %(arch)s VM cannot have a %(model)s network card"), arch=data["arch"], model=data["net_model"])
        if data["add_cdrom"] != "None" and data["add_cdrom"] not in cdrom_buses:
            raise util.OperationError(_("A CD-ROM cannot use the %(bus)s bus"), bus=data["add_cdrom"])
        if data["cloud_init"]:
            if data["add_cdrom"] == "None":
                raise util.OperationError(_("The cloud-init seed is read from a CD-ROM: choose its bus"))
            pool = conn.get_storage(_seed_pool(data))
            if util.get_xml_path(pool.XMLDesc(0), "/pool/@type") not in FILE_POOL_TYPES:
                raise util.OperationError(_("The cloud-init seed needs a directory storage pool for the disk"))
        _check_macs(conn, data)
        _check_networks(conn, data)
        if data["firmware"] and data["firmware"] not in conn.get_firmwares(data["arch"], data["machine"]):
            raise util.OperationError(_("This host offers no firmware %(firmware)s"), firmware=data["firmware"])
        if data["tpm"] and not conn.get_tpm_model(data["arch"], data["machine"]):
            raise util.OperationError(_("This host offers no TPM 2.0: install swtpm on it"))

    def plan(self, user, params):
        compute = Compute.objects.get(pk=params["compute"])
        keys = vm_claims(compute, params["name"])
        # the volumes it is made from: not while a download writes them; a writable one
        # exclusive, as an attach holds it, a template or an image in a CD-ROM shared
        if params["template"]:
            keys[claims.volume_key(compute.pk, params["template_pool"], params["template"])] = Claim.SHARED
        for image, (device, _bus) in zip(filter(None, params["images"].split(",")), params["devices"]):
            pool, _sep, name = image.partition("/")
            key = claims.volume_key(compute.pk, pool, name)
            if keys.get(key) != Claim.EXCLUSIVE:  # one given twice keeps its writable claim
                keys[key] = Claim.SHARED if device == "cdrom" else Claim.EXCLUSIVE
        return Plan(claims=keys, resource=claims.compute_key(compute.pk),
                    label=f"{compute.name}/{params['name']}",
                    intent={"compute": compute.pk, "uuid": str(uuid4()), "name": params["name"]})

    def precheck(self, op, ctx):
        if op.user is None or not op.user.is_active or not op.user.is_superuser:
            raise PermissionDenied
        # a VM found on a host since the job was queued may have taken the name
        if Instance.objects.filter(name__exact=op.params["name"]).exists():
            raise util.OperationError(_("There is an instance with same name. Remove it and try again!"))
        c = Compute.objects.get(pk=op.params["compute"])
        c.refuse_new_vms()  # put in maintenance since the job was queued
        conn = wvmCreate(c.hostname, c.login, c.password, c.type)
        if op.params["name"] in conn.get_instances():
            raise util.OperationError(_("A virtual machine with this name already exists"))
        _check_disk_name(conn, op.params)
        _check_macs(conn, op.params)
        _check_networks(conn, op.params)  # one deleted since the job was queued

    def run(self, op, ctx):
        data = op.params
        io_mode = _disk_io(data)  # Settings may have changed since the job was asked for
        c = Compute.objects.get(pk=data["compute"])
        conn = wvmCreate(c.hostname, c.login, c.password, c.type)
        meta_prealloc = bool(data["meta_prealloc"])
        default_bus = app_settings.INSTANCE_VOLUME_DEFAULT_BUS
        default_disk_format = app_settings.INSTANCE_VOLUME_DEFAULT_FORMAT
        default_disk_owner_uid = int(app_settings.INSTANCE_VOLUME_DEFAULT_OWNER_UID)
        default_disk_owner_gid = int(app_settings.INSTANCE_VOLUME_DEFAULT_OWNER_GID)

        def volume(path, device="disk", bus=default_bus):
            return {
                "path": path,
                "type": conn.get_volume_format_type(path),
                "device": device,
                "bus": bus,
                "scsi_model": app_settings.INSTANCE_VOLUME_DEFAULT_SCSI_CONTROLLER if bus == "scsi" else None,
                "cache_mode": data["cache_mode"],
                "discard_mode": app_settings.INSTANCE_VOLUME_DEFAULT_DISCARD,
                "detect_zeroes_mode": app_settings.INSTANCE_VOLUME_DEFAULT_DETECT_ZEROES,
                "io_mode": io_mode,
            }

        ctx.record_intent()
        ctx.set_phase(gettext_noop("Copying disks"))
        created = []  # volumes this job allocated
        volume_list = []
        try:
            if data["hdd_size"]:
                path = conn.create_volume(data["storage"], data["name"], data["hdd_size"], default_disk_format,
                                          meta_prealloc, default_disk_owner_uid, default_disk_owner_gid)
                created.append(path)
                volume_list.append(volume(path))
            elif data["template"]:
                path = conn.clone_from_template(data["name"], conn.get_volume_path(data["template"], data["template_pool"]), data["storage"],
                                                meta_prealloc, default_disk_owner_uid, default_disk_owner_gid)
                created.append(path)
                volume_list.append(volume(path))
            else:
                for image, (device, bus) in zip(data["images"].split(","), data["devices"]):
                    pool, _sep, name = image.partition("/")  # an existing volume is "pool/volume"
                    volume_list.append(volume(conn.get_volume_path(name, pool), device, bus))

            if data["cloud_init"]:
                ctx.set_phase(gettext_noop("Writing the cloud-init seed"))
                keys = UserSSHKey.objects.filter(user=op.user).values_list("keypublic", flat=True)
                user_data = render_to_string("user_data", {"instance_keys": list(keys)})
                seed = conn.create_seed(_seed_pool(data), op.intent["uuid"], data["name"], user_data)
                created.append(seed)
                volume_list.append(volume(seed, "cdrom", data["add_cdrom"]))

            ctx.set_phase(gettext_noop("Defining the VM"))
            conn.create_instance(
                name=data["name"],
                memory=data["memory"],
                vcpu=data["vcpu"],
                vcpu_mode=data["vcpu_mode"],
                uuid=op.intent["uuid"],
                arch=data["arch"],
                machine=data["machine"],
                firmware=data["firmware"],
                volumes=volume_list,
                networks=data["networks"],
                virtio=data["virtio"],
                listener_addr=data["listener_addr"],
                nwfilter=data["nwfilter"],
                net_model="virtio" if data["net_model"] == "default" else data["net_model"],
                video=data["video"],
                console_pass="random",  # without one, anyone reaching the VNC port is in
                mac=data["mac"],
                qemu_ga=data["qemu_ga"],
                add_cdrom=data["add_cdrom"],
                add_input=data["add_input"],
                tpm_model=conn.get_tpm_model(data["arch"], data["machine"]) if data["tpm"] else None,
                panic_model=conn.get_panic_model(data["arch"], data["machine"]),
            )
        except Exception as err:
            # a definition whose answer was lost may have gone through: then, or
            # when the host cannot tell, the volumes stay and recovery decides
            try:
                conn.wvm.lookupByUUIDString(op.intent["uuid"])
                defined = True
            except libvirtError as lookup:
                defined = lookup.get_error_code() != VIR_ERR_NO_DOMAIN
            if defined:
                raise
            # the VM is not defined: its new volumes go
            leftovers = []
            for path in created:
                try:
                    conn.delete_volume(path)
                except libvirtError:
                    leftovers.append(path)
            if leftovers and not isinstance(err, REPORTED):  # a fault of the panel is not shown as it is
                raise util.OperationError(_("The panel failed unexpectedly; its log has the details. "
                                            "Remove these volumes by hand: %(volumes)s"),
                                          volumes=", ".join(leftovers)) from err
            if leftovers:
                raise util.OperationError(_("%(error)s. Remove these volumes by hand: %(volumes)s"),
                                          error=err, volumes=", ".join(leftovers)) from err
            raise
        record_vm(op, owner=False)
        return {}

    def reconcile(self, op):
        data = op.params
        pool, names = _disk_names(data)
        pools = {pool} if names else set()
        if data.get("cloud_init"):
            names.append(f"cidata-{op.intent['uuid']}.iso")
            pools.add(_seed_pool(data))
        return vm_outcome(op, owner=False, volumes=names, pools=sorted(pools))

    def log_entry(self, op, state):
        return _log(op, state, "create")


MIGRATE_OPTIONS = ("live", "unsafe", "offline", "autoconverge", "compress", "delete_source", "running_only")


def migration_target(instance, target_pk):
    """The destination; refused when the VM is already there, also under
    another record of its host, it is in maintenance, it cannot be reached,
    or it cannot run the VM: none of its architecture (an ARM VM, an x86
    host), or only emulated ones for a KVM VM. Only the VM's architecture and
    domain type are the VM's: the rest holds for every VM of its host."""
    target = Compute.objects.get(pk=target_pk)
    if target.pk == instance.compute_id:
        raise util.OperationError(_("The instance is already on %(compute)s"), compute=target.name)
    target.refuse_new_vms()
    if not target.status:
        raise util.OperationError(_("%(compute)s is not reachable"), compute=target.name)
    host = target.proxy
    if host.host_uuid() == instance.compute.proxy.host_uuid():
        raise util.OperationError(_("%(compute)s is the VM's own host under another name"), compute=target.name)
    domain_types = host.get_hypervisors_domain_types().get(instance.arch)
    if not domain_types:
        raise util.OperationError(_("%(compute)s runs no %(arch)s VMs"), compute=target.name, arch=instance.arch)
    if instance.domain_type not in domain_types:
        raise util.OperationError(_("%(compute)s runs %(arch)s VMs only emulated, without KVM"),
                                  compute=target.name, arch=instance.arch)
    return target


def _connect(compute_pk):
    c = Compute.objects.get(pk=compute_pk)
    return wvmConnect(c.hostname, c.login, c.password, c.type)


def _domain(compute_pk, uuid):
    """The VM on the compute, or None when it has none there."""
    try:
        return _connect(compute_pk).wvm.lookupByUUIDString(uuid)
    except libvirtError as err:
        if err.get_error_code() != VIR_ERR_NO_DOMAIN:
            raise  # unreachable: recovery waits and retries
        return None


def _shut_off_again(op, dom):
    """A shut-off VM the migration started paused, left running by a job that stopped."""
    if op.intent.get("shut_off") and dom.isActive():
        dom.destroy()


def _remove_copies(op):
    """The disk copies a migration that stopped made on the destination,
    which has no VM of it: they would take the space and refuse the next
    try (a copy never replaces a file). One that cannot go is logged."""
    if not op.intent.get("copies"):
        return
    target = Compute.objects.get(pk=op.params["target"])
    dest = wvmInstances(target.hostname, target.login, target.password, target.type)
    try:
        copies = [{"pool": dest.wvm.storagePoolLookupByName(c["pool"]), "dest": c["dest"]} for c in op.intent["copies"]]
        dest.remove_partial_copies(op.intent["uuid"], copies, util.OperationError("the migration stopped"))
    except (libvirtError, util.OperationError) as err:
        source, _sep, name = op.resource_label.rpartition("/")
        write(op.username, source, name, f"VM {name}: remove the partial disk copies on {target.name}: "
              f"{safe_text(err)}", False, op.client_ip, op.intent["uuid"])


def _moved(op, dest):
    """What migrate_instance does once libvirt moved the VM, for a job that
    stopped before it: autostart is per host, and the source keeps the
    NVRAM file. The job's result, with a warning for a step that failed."""
    notes = []
    source, _sep, name = op.resource_label.rpartition("/")
    target = Compute.objects.get(pk=op.params["target"]).name

    def failed(action, err):  # as migrate_instance logs its later steps
        write(op.username, source, name, f"VM {name}: {action}: {safe_text(err)}", False, op.client_ip, op.intent["uuid"])

    if op.intent.get("autostart"):
        try:
            dest.setAutostart(1)
        except libvirtError as err:
            notes += say(_("The VM migrated, but autostart could not be set on the destination: %(error)s"),
                         error=err)
            failed(f"restore autostart on {target}", err)
    if nvram := op.intent.get("nvram"):
        try:
            _connect(op.intent["compute"]).remove_nvram(nvram, _connect(op.params["target"]))
        except libvirtError as err:
            notes += say(_("The VM migrated, but its NVRAM file stays on the source: %(error)s"), error=err)
            failed(f"remove NVRAM file {nvram} on the source", err)
    return {"warning": notes} if notes else {}


@register
class MigrateInstance(Kind):
    name = "instance.migrate"
    label = gettext_noop("Migrate VM")
    cancellable = True  # libvirt aborts a migration; the VM keeps running on the source
    progress_bytes = True  # libvirt job data processed/total

    def normalize(self, raw):
        # disk_pools: {target: pool of the destination} of the disks to copy there
        # source: the host a bulk migration takes the VM from; one that left it since is refused
        return {"instance": int(raw["instance"]), "target": int(raw["target"]),
                "source": int(raw["source"]) if raw.get("source") else None,
                "disk_pools": {str(k): str(v) for k, v in (raw.get("disk_pools") or {}).items() if v},
                **{k: bool(raw.get(k)) for k in MIGRATE_OPTIONS}}

    def validate(self, user, params):
        if not user.is_superuser:
            raise PermissionDenied
        migration_target(_instance(params["instance"]), params["target"])

    def plan(self, user, params):
        instance = _instance(params["instance"])
        if params["source"] not in (None, instance.compute_id):
            raise util.OperationError(MOVED)
        keys = vm_claims(Compute.objects.get(pk=params["target"]), instance.name)
        # migrations share the hosts' VM sets, so a host's VMs migrate several at once;
        # creates, clones, deletes and the VM list reconcile still wait for them
        keys.update({claims.reconcile_key(params["target"]): Claim.SHARED,
                     claims.compute_key(instance.compute_id): Claim.SHARED,
                     claims.reconcile_key(instance.compute_id): Claim.SHARED,
                     claims.instance_key(instance.uuid): Claim.EXCLUSIVE})
        if params["disk_pools"]:
            # a copy takes its file's name in the chosen pool; the source file may go
            for disk in instance.proxy.get_disk_devices():
                if pool := params["disk_pools"].get(disk["dev"]):
                    keys[claims.volume_key(params["target"], pool, os.path.basename(disk["path"]))] = Claim.EXCLUSIVE
                    if disk["storage"]:
                        keys[claims.volume_key(instance.compute_id, disk["storage"], disk["image"])] = Claim.EXCLUSIVE
        return Plan(claims=keys, resource=claims.instance_key(instance.uuid),
                    label=f"{instance.compute.name}/{instance.name}",
                    intent={"compute": instance.compute_id, "uuid": instance.uuid})

    def precheck(self, op, ctx):
        if op.user is None or not op.user.is_active or not op.user.is_superuser:
            raise PermissionDenied
        instance = _instance(op.params["instance"])
        if instance.compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)
        migration_target(instance, op.params["target"])

    def run(self, op, ctx):
        p = op.params
        instance = _instance(p["instance"])
        # a shut-off VM may migrate started paused (migrate_running): recovery shuts it off again;
        # it also does what migrate_instance does after the move (_moved)
        proxy = instance.proxy
        ctx.record_intent(shut_off=proxy.get_status() == 5, autostart=proxy.get_autostart(), nvram=proxy.get_nvram())
        ctx.set_phase(gettext_noop("Migrating the VM"))
        try:
            utils.migrate_instance(Compute.objects.get(pk=p["target"]), instance, op.user,
                                   disk_pools=p["disk_pools"], ip=op.client_ip,
                                   on_moved=lambda: ctx.record_intent(outcome_logged=True),
                                   on_copy=lambda copies: ctx.record_intent(copies=copies),
                                   **{k: p[k] for k in MIGRATE_OPTIONS})
        except Exception as err:
            # migrate_instance wrote the error's Logs row; recovery reads where the VM is,
            # also after a cancel: a migration may end with an error and the VM moved
            ctx.record_intent(failure_logged=True)
            if not isinstance(err, libvirtError):
                raise
            # a superuser's job: libvirt's words, which a host the source cannot
            # reach for the migration would hide behind "cannot be reached";
            # ours keep their text and values
            if isinstance(err, util.OperationError):
                raise
            raise util.OperationError(str(err)) from err
        return {}

    def log_entry(self, op, state):
        """A row for an end migrate_instance did not log: refused before it
        ran, cancelled while queued, or ended by recovery other than the
        failure migrate_instance logged."""
        if op.intent.get("outcome_logged") or (op.intent.get("failure_logged") and state == Operation.FAILED):
            return None
        target = Compute.objects.filter(pk=op.params["target"]).values_list("name", flat=True).first()
        return _log(op, state, f"migrate to {target}")

    def progress(self, op):
        info = _proxy(_instance(op.params["instance"])).instance.jobInfo()
        return (info[4], info[3]) if info[3] else None

    def cancel(self, op):
        dom = _proxy(_instance(op.params["instance"])).instance
        # the worker sends a cancel once: one that comes before libvirt began
        # the migration waits for it, or for the job to end without it. The job is
        # asked for last: once it ended, a migration libvirt runs is another job's
        while _active(op) and not _libvirt_busy(dom):
            time.sleep(1)
        if _active(op):
            # an error (the migration ended meanwhile) goes to the worker log
            dom.abortJob()

    def reconcile(self, op):
        source = _domain(op.intent["compute"], op.intent["uuid"])
        dest = _domain(op.params["target"], op.intent["uuid"])
        if source is not None and _libvirt_busy(source):
            return Outcome(Operation.RUNNING, phase=gettext_noop("libvirt is still migrating the VM"))
        if source is None and dest is not None:
            instance = Instance.objects.filter(pk=op.params["instance"], compute_id=op.intent["compute"]).first()
            if instance is not None:  # the job stopped before it moved the record
                utils.record_migration(instance, Compute.objects.get(pk=op.params["target"]))
            _shut_off_again(op, dest)
            return Outcome(Operation.SUCCEEDED, result=_moved(op, dest))
        if source is not None and dest is None:
            _shut_off_again(op, source)
            _remove_copies(op)
            if op.cancel_requested:
                return Outcome(Operation.CANCELLED)
            return Outcome(Operation.FAILED, error=say(_("The VM stayed on the source host")))
        return Outcome(Operation.UNCERTAIN, error=say(_(
            "The VM is on both computes or on neither; check them, then resolve this job.")))


DISK_DEV = re.compile(r"[a-z][a-z0-9]*")


def _movable(user, params):
    """The disk move's VM, for a superuser, and its plan (disk_move_plan)."""
    if user is None or not user.is_active or not user.is_superuser:
        raise PermissionDenied
    instance = _instance(params["instance"])
    return instance, _proxy(instance).disk_move_plan(params["dev"], params["pool"])


@register
class MoveDisk(Kind):
    """A disk of a VM to another storage pool of its host (disk_move_plan)."""

    name = "disk.move"
    label = gettext_noop("Move disk")
    cancellable = True  # a block copy is aborted; a shut-off VM's volume copy runs to its end
    progress_bytes = True  # libvirt block job cur/end

    def normalize(self, raw):
        dev = str(raw.get("dev", ""))
        if not DISK_DEV.fullmatch(dev):
            raise util.OperationError(_("Choose a disk of the VM"))
        return {"instance": int(raw["instance"]), "dev": dev, "pool": str(raw.get("pool", ""))}

    def validate(self, user, params):
        _movable(user, params)

    def plan(self, user, params):
        instance, move = _movable(user, params)
        plan = _vm_plan(params)
        source_pool = move["volume"].storagePoolLookupByVolume().name()
        name = os.path.basename(move["path"])
        for pool in (source_pool, params["pool"]):
            plan.claims[claims.volume_key(instance.compute_id, pool, name)] = Claim.EXCLUSIVE
        return plan

    def precheck(self, op, ctx):
        instance, _move = _movable(op.user, op.params)
        if instance.compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)

    def run(self, op, ctx):
        instance, move = _movable(op.user, op.params)
        proxy = _proxy(instance)
        ctx.record_intent(path=move["path"], dest=move["dest"])
        ctx.set_phase(gettext_noop("Copying the disk"))
        try:
            proxy.move_disk(move)
        except libvirtError:
            op.refresh_from_db(fields=["cancel_requested"])
            # cancelled only when the copy stopped and the VM kept its file
            if op.cancel_requested and proxy.disk_named(move["dev"]) == {move["path"]} \
                    and not (move["running"] and proxy.instance.blockJobInfo(move["dev"], 0)):
                raise Cancelled from None
            raise
        # the move stands: a source file that cannot go is only left behind
        try:
            if not utils.used_anywhere(move["path"]):
                move["volume"].delete(0)
                return {"left_behind": []}
        except libvirtError:
            pass
        return {"left_behind": [move["path"]]}

    def progress(self, op):
        info = _proxy(_instance(op.params["instance"])).instance.blockJobInfo(op.params["dev"], 0)
        return (info["cur"], info["end"]) if info else None

    def cancel(self, op):
        dom = _proxy(_instance(op.params["instance"])).instance
        # the worker sends a cancel once: one before the copy began waits for it.
        # The job is asked for last: once it ended, a copy libvirt runs is another job's
        while _active(op) and dom.isActive() and not dom.blockJobInfo(op.params["dev"], 0):
            time.sleep(1)
        if _active(op) and dom.isActive():
            dom.blockJobAbort(op.params["dev"], 0)

    def reconcile(self, op):
        proxy = _recovery_proxy(op)
        if proxy is None:
            return Outcome(Operation.UNCERTAIN, error=say(GONE))
        dev, path, dest = op.params["dev"], op.intent.get("path"), op.intent.get("dest")
        dom = proxy.instance
        # a copy no worker waits for mirrors forever: it ends here
        if dest and dom.isActive() and dom.blockJobInfo(dev, 0):
            mirror = etree.fromstring(dom.XMLDesc(0)).xpath(f"devices/disk[target/@dev='{dev}']/mirror/source/@file")
            if mirror != [dest]:
                return Outcome(Operation.UNCERTAIN, error=say(_("Another block job runs on %(dev)s; check the VM"), dev=dev))
            dom.blockJobAbort(dev, 0)
        named = proxy.disk_named(dev)
        if named == {dest}:
            return Outcome(Operation.SUCCEEDED, result={"left_behind": [path]})
        if named == {path}:
            return Outcome(Operation.FAILED, error=say(_("The disk stayed in %(path)s; remove %(dest)s if it is there"),
                                                       path=path, dest=dest))
        return Outcome(Operation.UNCERTAIN, error=say(_("The definitions of %(dev)s name %(paths)s; check the VM"),
                                                      dev=dev, paths=", ".join(sorted(map(str, named)))))

    def log_entry(self, op, state):
        return _log(op, state, f"move disk {op.params['dev']} to pool {op.params['pool']}")


DISK_KEPT_BELOW = _("Disk %(path)s was kept: a disk file that stays needs it")
DISK_NOT_DELETED = _("The VM is removed, but disk %(path)s was not deleted: %(err)s")
DISK_SHARED = _("Disk %(path)s is used by another VM and was kept")


def _deletable(user, pk):
    """The delete view's rule: the VM's delete right."""
    from instances.views import get_instance

    if user is None or not user.is_active:
        raise PermissionDenied
    return get_instance(user, pk, perm_type="delete")


def _removed(op, recovering=False):
    """What follows the undefine: the VM's record, then the disk files the job
    chose before it stopped the VM; the job's result. Each disk has its own
    Logs row; a file that stays keeps the files below it, which it needs. In
    recovery a file already gone was deleted before the worker stopped."""
    Instance.objects.filter(compute_id=op.intent["compute"], uuid=op.intent["uuid"]).delete()
    compute = Compute.objects.get(pk=op.intent["compute"])
    conn = wvmConnect(compute.hostname, compute.login, compute.password, compute.type)
    notes, kept = [], set()
    for path in op.intent["to_delete"]:
        if path in kept:
            notes += say(DISK_KEPT_BELOW, path=path)
            continue
        try:
            conn.get_volume_by_path(path).delete(0)
        except util.ConnectionFailed:
            raise  # unreachable: recovery waits and retries
        except libvirtError as err:
            if recovering and err.get_error_code() == VIR_ERR_NO_STORAGE_VOL:
                continue
            notes += say(DISK_NOT_DELETED, path=path, err=err)
            write(op.username, compute.name, op.intent["name"], f"VM {op.intent['name']}: delete volume {path}: "
                  f"{safe_text(err)}", False, op.client_ip, op.intent["uuid"])
            try:
                while (path := conn.backing_path(path)) and path not in kept:
                    kept.add(path)
            except libvirtError:
                kept.update(op.intent["to_delete"])  # the files it needs are unknown: none of the rest goes
        else:
            write(op.username, compute.name, op.intent["name"], f"VM {op.intent['name']}: delete volume {path}",
                  True, op.client_ip, op.intent["uuid"])
    for path in op.intent["shared"]:
        notes += say(DISK_SHARED, path=path)
    return {"open": reverse("instances:index"), **({"warning": notes} if notes else {})}


@register
class DeleteInstance(Kind):
    """Undefine the VM, then remove its record and the disk files chosen
    before it was stopped. Recovery finishes a delete libvirt has done."""

    name = "instance.delete"
    label = gettext_noop("Delete VM")

    def normalize(self, raw):
        return {"instance": int(raw["instance"]), "delete_disk": bool(raw.get("delete_disk")),
                "delete_nvram": bool(raw.get("delete_nvram"))}

    def validate(self, user, params):
        unprotected(_deletable(user, params["instance"]))

    def plan(self, user, params):
        instance = _instance(params["instance"])
        # the whole compute: a file to delete must not be attached by another VM meanwhile
        return Plan(claims={claims.compute_key(instance.compute_id): Claim.EXCLUSIVE,
                            claims.instance_key(instance.uuid): Claim.EXCLUSIVE},
                    resource=claims.instance_key(instance.uuid), label=f"{instance.compute.name}/{instance.name}",
                    intent={"compute": instance.compute_id, "uuid": instance.uuid, "name": instance.name})

    def precheck(self, op, ctx):
        if unprotected(_deletable(op.user, op.params["instance"])).compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)

    def run(self, op, ctx):
        instance = _instance(op.params["instance"])
        proxy = _proxy(instance)
        to_delete, shared = [], []
        if op.params["delete_disk"]:
            # known before the VM is stopped: a host that cannot be checked stops nothing
            to_delete, shared = proxy.split_disk_paths_by_use(
                lambda own: utils.paths_used_on_other_computes(instance.compute, own))
        ctx.record_intent(to_delete=to_delete, shared=shared)
        ctx.set_phase(gettext_noop("Deleting the VM"))
        # paused and other active states stop too, or the VM runs on as a transient domain
        if proxy.instance.isActive():
            proxy.force_shutdown()
        # snapshot metadata goes with the domain; internal snapshot data stays in kept disk images
        flags = (VIR_DOMAIN_UNDEFINE_MANAGED_SAVE | VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA
                 | VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA)  # backup checkpoints go with the VM
        flags |= VIR_DOMAIN_UNDEFINE_NVRAM if op.params["delete_nvram"] else VIR_DOMAIN_UNDEFINE_KEEP_NVRAM
        proxy.delete(flags)
        return _removed(op)

    def reconcile(self, op):
        if _domain(op.intent["compute"], op.intent["uuid"]) is not None:
            return Outcome(Operation.FAILED, error=say(_("The VM was not deleted; it may have been shut off")))
        return Outcome(Operation.SUCCEEDED, result=_removed(op, recovering=True))

    def log_entry(self, op, state):
        return _log(op, state, "delete")


# the power actions the VM list's chosen VMs take, by the name its form sends: their job kind
POWER = {"start": "instance.start", "shutdown": "instance.shutdown", "force_off": "instance.force_off"}


def _powerable(user, pk):
    """The page's rule (_power_instance): an owner or a superuser, and not a VM an administrator paused."""
    from instances.views import _power_instance

    if user is None or not user.is_active:
        raise PermissionDenied
    try:
        return _power_instance(user, pk)
    except Http404:  # gone, or no longer the user's
        raise PermissionDenied from None


class _Power(Kind):
    """Starts, shuts down or forces off one VM chosen on the VM list: a job of
    its own, so each VM is held, checked when it runs, scheduled and recovered
    on its own, and has its own log row. A kind for each action, which its
    label names on the Jobs page."""

    action = ""  # its log row's words

    def normalize(self, raw):
        return {"instance": int(raw["instance"])}

    def validate(self, user, params):
        # the owner only: whether an administrator paused it is read by the worker, not in the request
        from instances.views import get_instance

        get_instance(user, params["instance"], perm_type="power")

    def plan(self, user, params):
        return _vm_plan(params)

    def precheck(self, op, ctx):
        if _powerable(op.user, op.params["instance"]).compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)

    def check(self, instance):
        """Refuses, before anything changes, a VM the action does not apply to."""
        raise NotImplementedError

    def power(self, proxy):
        raise NotImplementedError

    def done(self, dom):
        """Whether the VM, its domain or None when its host has none, is as the action leaves it, for recovery."""
        raise NotImplementedError

    def run(self, op, ctx):
        instance = _instance(op.params["instance"])
        self.check(instance)
        ctx.record_intent(powering=True)  # libvirt is asked from here: recovery reads what it did
        self.power(instance.proxy)
        return {}

    # recovery's word when the VM is not as the action leaves it
    not_done = gettext_noop("The VM was not powered")

    def reconcile(self, op):
        if not op.intent.get("powering"):
            return Outcome(Operation.FAILED, error=say(self.not_done))
        if self.done(_domain(op.intent["compute"], op.intent["uuid"])):
            return Outcome(Operation.SUCCEEDED)
        return Outcome(Operation.FAILED, error=say(self.not_done))

    def log_entry(self, op, state):
        return _log(op, state, self.action)


@register
class StartVM(_Power):
    name = "instance.start"
    label = gettext_noop("Start")
    action = "power on"

    def check(self, instance):  # the start button's checks
        if instance.is_template:
            raise util.OperationError(gettext_noop("Templates cannot be started."))
        if instance.proxy.get_status() != 5:
            raise util.OperationError(gettext_noop("The VM is not shut off"))
        instance.proxy.check_start_hostdevs()
        instance.compute.refuse_start()

    def power(self, proxy):
        proxy.start()

    def done(self, dom):  # running: not a guest that crashed while starting
        return dom is not None and dom.state()[0] == VIR_DOMAIN_RUNNING


@register
class ShutdownVM(_Power):
    name = "instance.shutdown"
    label = gettext_noop("Shut down")
    action = "power off"

    def check(self, instance):
        if instance.proxy.get_status() != 1:
            raise util.OperationError(gettext_noop("The VM is not running"))

    not_done = gettext_noop("The VM was still running when the job was checked: its guest may still shut it down")

    def power(self, proxy):
        proxy.shutdown()

    def done(self, dom):  # shut off, or gone: a transient VM is removed as it stops
        return dom is None or not dom.isActive()


@register
class ForceOffVM(_Power):
    name = "instance.force_off"
    label = gettext_noop("Force off")
    action = "force off"

    def check(self, instance):
        if instance.proxy.get_status() == 5:
            raise util.OperationError(gettext_noop("The VM is already shut off"))

    def power(self, proxy):
        proxy.force_shutdown()

    def done(self, dom):  # shut off, or gone: a transient VM is removed as it stops
        return dom is None or not dom.isActive()


@register
class TrimVM(Kind):
    """Has a running VM's guest agent trim the free space of its file systems (guest-fstrim): a disk whose
    discard mode is unmap passes it on, and its image file shrinks. Trimming again is harmless."""

    name = "instance.fstrim"
    label = gettext_noop("Free unused space")
    time_limit = 1800  # the agent's wait (FSTRIM_TIMEOUT): over time is only noted

    def normalize(self, raw):
        return {"instance": int(raw["instance"])}

    def validate(self, user, params):
        if not user.is_superuser:  # as the Disks tab's other superuser controls
            raise PermissionDenied

    def plan(self, user, params):
        return _vm_plan(params)

    def precheck(self, op, ctx):
        if op.user is None or not (op.user.is_active and op.user.is_superuser):  # still, when it runs
            raise PermissionDenied
        if _instance(op.params["instance"]).compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)

    def run(self, op, ctx):
        instance = _instance(op.params["instance"])
        proxy = instance.proxy
        if proxy.get_status() != 1:
            raise util.OperationError(gettext_noop("The VM is not running"))
        if not proxy.is_agent_ready():
            raise util.OperationError(gettext_noop("The guest agent is not connected"))
        ctx.record_intent(trimming=True)  # the guest is asked from here
        trimmed = proxy.fstrim()
        if trimmed and all(fs["error"] for fs in trimmed):  # the guest refused every file system
            raise util.OperationError(gettext_noop("No file system was trimmed: %(errors)s"),
                                      errors="; ".join(f"{fs['path']}: {fs['error']}" for fs in trimmed))
        result = {"trimmed": trimmed}
        if not instance.discard_unmap:
            result["warning"] = say(NO_DISCARD)
        return result

    def reconcile(self, op):
        return Outcome(Operation.FAILED, error=say(gettext_noop(
            "The job stopped before the guest answered; trimming again is harmless")))

    def log_entry(self, op, state):
        return _log(op, state, "free unused space")


NO_DISCARD = _("No disk of the running VM has the discard mode unmap: its image files keep their size. Set it in "
               "a disk's device details; it takes effect at the VM's next start.")

VM_FAULT = _("VM fault: %(vm)s")
VM_FAULT_TEXT = _("%(vm)s on %(host)s: %(reason)s")


def watch_faults():
    """Alerts once when a fault stops or pauses a VM (instances.states.REASONS), while an alert channel is set:
    each host's VMs read in one call, all hosts at once (utils.host_domain_states); a host that does not answer
    is read again at the next pass. Without a channel nothing is told, nor kept as told."""
    if not any(alerts.channels()):
        Instance.objects.exclude(fault="").update(fault="")
        return
    computes = list(Compute.objects.all())
    states = utils.host_domain_states(computes)
    for compute in computes:
        domains = states[compute.pk]
        if domains is None:
            continue
        for vm in Instance.objects.filter(compute=compute):
            _name, state, reason = domains.get(vm.uuid, (None, None, None))
            why = state_reason(state, reason)
            fault = f"{state}:{reason}" if why else ""
            if fault == vm.fault:
                continue
            if why:
                alerts.alert(say(VM_FAULT, vm=vm.name), say(VM_FAULT_TEXT, vm=vm.name, host=compute.name, reason=str(why)))
            Instance.objects.filter(pk=vm.pk).update(fault=fault)


register_periodic(watch_faults)
