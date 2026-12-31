import io
import json
import string

import pycdlib
from vrtManager import util
from vrtManager.util import WATCHDOG_ACTIONS, is_arm_virt, needs_watchdog
from vrtManager.connection import wvmConnect
from vrtManager.storage import rbd_source_children, wvmStorage

# libvirt's CPU modes a new VM can have; any other value is a CPU model's name (mode custom)
CPU_MODES = ("host-model", "host-passthrough", "maximum")
# the PCIe root ports of a new q35 or virt VM, its devices' and the spare ones together
PCIE_ROOT_PORTS = 14


def cpu_choices(dom_caps):
    """The CPU modes and named models a new VM can have on a host, from its
    domain capabilities (get_dom_capabilities)."""
    return [mode for mode in dom_caps["cpu_modes"] if mode in CPU_MODES] + dom_caps.get("cpu_custom_models", [])


def nocloud_seed(instance_id, hostname, user_data):
    """A cloud-init NoCloud seed: an ISO labelled cidata with the VM's
    meta-data and user-data, read at first boot without the network.
    cloud-init runs again only for a new instance-id."""
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, joliet=3, rock_ridge="1.09", vol_ident="cidata")
    # JSON is YAML whose values stay strings: a VM named 123 or yes keeps its name
    meta_data = json.dumps({"instance-id": instance_id, "local-hostname": hostname})
    files = {"meta-data": meta_data, "user-data": user_data}
    for name, text in files.items():
        data = text.encode()
        iso_name = name.replace("-", "").upper()
        iso.add_fp(io.BytesIO(data), len(data), f"/{iso_name}.;1", rr_name=name, joliet_path=f"/{name}")
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    return out.getvalue()


class wvmCreate(wvmConnect):
    def create_volume(self, storage, name, size, image_format, metadata=False, disk_owner_uid=0, disk_owner_gid=0):
        """A new volume of size GiB in the pool storage, as the Storage page makes one; its path."""
        stg = wvmStorage(self.host, self.login, self.passwd, self.conn, storage)
        name = stg.create_volume(name, size, image_format, metadata, disk_owner_uid, disk_owner_gid)
        return stg.get_volume(name).path()

    def get_volume_format_type(self, path):
        vol = self.get_volume_by_path(path)
        return util.vol_driver_type(util.get_xml_path(vol.XMLDesc(0), "/volume/target/format/@type"))

    def get_volume_path(self, volume, pool):
        """The path of that volume of the pool; None if an active pool has no such volume."""
        stg = self.get_storage(pool)
        if stg.info()[0] != 0:
            stg.refresh(0)
            if volume in stg.listVolumes():
                return stg.storageVolLookupByName(volume).path()

    def get_storage_by_vol_path(self, vol_path):
        vol = self.get_volume_by_path(vol_path)
        return vol.storagePoolLookupByVolume()

    def clone_from_template(self, clone, template, storage=None, metadata=False, disk_owner_uid=0, disk_owner_gid=0):
        """A copy of the template volume (its path) as the new VM's disk, in the pool storage or the template's; its path."""
        vol = self.get_volume_by_path(template)
        stg = wvmStorage(self.host, self.login, self.passwd, self.conn, storage or vol.storagePoolLookupByVolume().name())
        name = stg.clone_name(clone, util.get_xml_path(vol.XMLDesc(0), "/volume/target/format/@type"))
        return stg.clone_volume(vol, name, metadata=metadata, disk_owner_uid=disk_owner_uid, disk_owner_gid=disk_owner_gid)

    def _defineXML(self, xml):
        self.wvm.defineXML(xml)

    def delete_volume(self, path):
        vol = self.get_volume_by_path(path)
        vol.delete()

    def create_seed(self, pool, uuid, hostname, user_data):
        """The VM's NoCloud seed as a volume cidata-<uuid>.iso in the pool; its path."""
        seed = nocloud_seed(uuid, hostname, user_data)
        return self.upload_volume(self.get_storage(pool), f"cidata-{uuid}.iso", seed).path()

    def create_instance(
        self,
        name,
        memory,
        vcpu,
        vcpu_mode,
        uuid,
        arch,
        machine,
        firmware,
        volumes,
        networks,
        nwfilter,
        virtio,
        listener_addr,
        net_model="virtio",
        video="vga",
        console_pass="random",
        mac=None,
        qemu_ga=True,
        add_cdrom="sata",
        add_input="default",
        tpm_model=None,
        panic_model=None,
    ):
        """
        Create VM function. firmware: BIOS, UEFI or UEFI Secure Boot, of
        get_firmwares; tpm_model: an emulated TPM 2.0 of get_tpm_model, or none;
        panic_model: the guest's panic device (get_panic_model), or none.
        """
        caps = self.get_capabilities(arch)
        dom_caps = self.get_dom_capabilities(arch, machine)

        memory = int(memory) * 1024

        xml = f"""
                <domain type='{dom_caps["domain"]}'>
                  <name>{name}</name>
                  <description>None</description>
                  <uuid>{uuid}</uuid>
                  <memory unit='KiB'>{memory}</memory>
                  <vcpu>{vcpu}</vcpu>"""

        secure_boot = firmware == "UEFI Secure Boot"
        if dom_caps["os_support"] == "yes":
            # UEFI: libvirt picks the firmware and its variables, for Secure
            # Boot one with Microsoft's keys enrolled
            efi = " firmware='efi'" if firmware in ("UEFI", "UEFI Secure Boot") else ""
            xml += f"""<os{efi}>
                          <type arch='{arch}' machine='{machine}'>{caps["os_type"]}</type>"""
            if secure_boot:
                xml += """<firmware>
                            <feature enabled='yes' name='secure-boot'/>
                            <feature enabled='yes' name='enrolled-keys'/>
                          </firmware>"""
            elif efi:
                xml += """<firmware><feature enabled='no' name='secure-boot'/></firmware>"""
            xml += """    <boot dev='hd'/>
                          <boot dev='cdrom'/>
                          <bootmenu enable='yes'/>"""
            xml += """</os>"""

        if caps["features"]:
            xml += """<features>"""
            for feat in [x for x in ("acpi", "apic", "pae",) if x in caps["features"]]:
                xml += f"""<{feat}/>"""
            if secure_boot:
                xml += """<smm state="on"/>"""
            xml += """</features>"""

        # a named model is that model or none: libvirt checks before the start that the host runs it
        if vcpu_mode in CPU_MODES:
            xml += f"""<cpu mode='{vcpu_mode}'/>"""
        else:
            xml += f"""<cpu mode='custom' match='exact'><model fallback='forbid'>{vcpu_mode}</model></cpu>"""

        xml += """
                  <clock offset="utc"/>
                  <on_poweroff>destroy</on_poweroff>
                  <on_reboot>restart</on_reboot>
                  <on_crash>restart</on_crash>
                """
        xml += """<devices>"""

        vd_disk_letters = list(string.ascii_lowercase)
        fd_disk_letters = list(string.ascii_lowercase)
        hd_disk_letters = list(string.ascii_lowercase)
        sd_disk_letters = list(string.ascii_lowercase)
        def get_letter(bus_type):
            if bus_type == "ide":
                return hd_disk_letters.pop(0)
            elif bus_type in ["sata", "scsi"]:
                return sd_disk_letters.pop(0)
            elif bus_type == "fdc":
                return fd_disk_letters.pop(0)
            elif bus_type == "virtio":
                return vd_disk_letters.pop(0)
            else:
                return sd_disk_letters.pop(0)
        

        for volume in volumes:
            disk_opts = ""
            if volume["cache_mode"] is not None and volume["cache_mode"] != "default":
                disk_opts += f"cache='{volume['cache_mode']}' "
            if volume["io_mode"] is not None and volume["io_mode"] != "default":
                disk_opts += f"io='{volume['io_mode']}' "
            if volume["discard_mode"] is not None and volume["discard_mode"] != "default":
                disk_opts += f"discard='{volume['discard_mode']}' "
            if volume["detect_zeroes_mode"] is not None and volume["detect_zeroes_mode"] != "default":
                disk_opts += f"detect_zeroes='{volume['detect_zeroes_mode']}' "

            stg = self.get_storage_by_vol_path(volume["path"])
            stg_type = util.get_xml_path(stg.XMLDesc(0), "/pool/@type")

            if volume["device"] == "cdrom":
                add_cdrom = "None"

            if stg_type == "rbd":
                xml += f"""<disk type='network' device='disk'>
                            <driver name='qemu' type='{volume["type"]}' {disk_opts} />
                            <source protocol='rbd' name='{util.xml_escape(volume["path"])}'>{rbd_source_children(stg)}</source>"""
            else:
                xml += f"""<disk type='file' device='{volume["device"]}'>"""
                xml += f""" <driver name='qemu' type='{volume["type"]}' {disk_opts}/>"""
                xml += f""" <source file='{util.xml_escape(volume["path"])}'/>"""

            if volume.get("bus") in dom_caps["disk_bus"]:
                dev_prefix = util.vol_dev_type(volume.get("bus"))
                xml += """<target dev='%s%s' bus='%s'/>""" % (dev_prefix, get_letter(volume.get("bus")), volume.get("bus"))
            else:
                xml += """<target dev='sd%s'/>""" % get_letter("sata")
            xml += """</disk>"""

            if volume.get("bus") == "scsi":
                xml += f"""<controller type='scsi' model='{volume.get('scsi_model')}'/>"""

        if add_cdrom != "None":
            xml += """<disk type='file' device='cdrom'>
                          <driver name='qemu' type='raw'/>
                          <source file = '' />
                          <readonly/>"""
            if add_cdrom in dom_caps["disk_bus"]:
                dev_prefix = util.vol_dev_type(add_cdrom)
                xml += """<target dev='%s%s' bus='%s'/>""" % (dev_prefix, get_letter(add_cdrom), add_cdrom)
            xml += """</disk>"""

        # NICs without a given MAC get one from libvirt
        macs = mac.split(",") if mac else []
        for idx, net in enumerate(networks.split(",")):
            xml += """<interface type='network'>"""
            if idx < len(macs):
                xml += f"""<mac address='{macs[idx].strip()}'/>"""
            xml += f"""<source network='{util.xml_escape(net)}'/>"""
            if nwfilter:
                xml += f"""<filterref filter='{util.xml_escape(nwfilter)}'/>"""
            if virtio:
                xml += f"""<model type='{net_model}'/>"""
            xml += """</interface>"""

        if console_pass == "random":
            console_pass = "passwd='" + util.randomPasswd(8) + "'"  # the length VNC allows
        elif console_pass != "":
            console_pass = "passwd='" + console_pass + "'"

        # No bare USB controller: libvirt adds the machine's default
        # (qemu-xhci on q35) for USB inputs; a bare one is piix3-uhci. ARM's
        # virt machine has no default: the VM gets qemu-xhci.
        if add_input != "None":
            if add_input in ("default", "usb") and is_arm_virt(arch, machine):
                xml += "<controller type='usb' model='qemu-xhci'/>"
            if add_input in dom_caps["disk_bus"]:
                xml += f"""<input type='mouse' bus='{add_input}'/>"""
                xml += f"""<input type='keyboard' bus='{add_input}'/>"""
                xml += f"""<input type='tablet' bus='{add_input}'/>"""
            else:
                xml += """<input type='mouse'/>"""
                xml += """<input type='keyboard'/>"""
                xml += """<input type='tablet'/>"""

        xml += f"""
                <graphics type='vnc' port='-1' autoport='yes' {console_pass} listen='{listener_addr}'/>
                <console type='pty'/> """

        if qemu_ga and virtio:
            xml += """ <channel type='unix'>
                            <target type='virtio' name='org.qemu.guest_agent.0'/>
                       </channel>"""

        xml += f""" <video>
                      <model type='{video}'/>
                   </video>"""
        if tpm_model:
            xml += f"""<tpm model='{tpm_model}'><backend type='emulator' version='2.0'/></tpm>"""
        # on_crash restart acts on a crash the guest reports and the watchdog on a hang, once the guest arms it
        if panic_model:
            xml += f"""<panic model='{panic_model}'/>"""
        if needs_watchdog(arch, machine):
            xml += f"""<watchdog model='i6300esb' action='{WATCHDOG_ACTIONS["restart"]}'/>"""
        # q35 and ARM's virt plug each PCIe device (a virtio disk, a NIC) into
        # a root port of its own and libvirt makes only as many as the VM is
        # defined with: as virt-install, 14 ports, so a running VM can take
        # more devices
        if "q35" in machine or is_arm_virt(arch, machine):
            xml += "<controller type='pci' model='pcie-root'/>"
            xml += "<controller type='pci' model='pcie-root-port'/>" * PCIE_ROOT_PORTS
        xml += """
              </devices>
            </domain>"""
        return self._defineXML(xml)
