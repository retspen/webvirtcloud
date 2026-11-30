"""Reach asks each host pair and each directory once, however many VMs and
destinations a page asks about."""

from unittest.mock import MagicMock, patch

from computes.models import Compute
from computes.reach import Reach
from django.test import RequestFactory, TestCase
from instances.models import Instance
from libvirt import libvirtError
from vrtManager import util

XML = ("<domain type='kvm'><os><type arch='{arch}'>hvm</type></os><devices><disk type='file'>"
       "<source file='/shared/{name}.qcow2'/><target dev='vda'/></disk></devices></domain>")


class ReachTests(TestCase):
    def test_hosts_and_directories_are_asked_once(self):
        source = Compute.objects.create(name="re", hostname="192.0.2.60", login="", password="", type=4)
        targets = [Compute.objects.create(name=f"re-{n}", hostname=f"192.0.2.6{n}", login="", password="", type=4)
                   for n in (1, 2)]
        vms = [Instance.objects.create(compute=source, name=f"re-vm{n}", uuid=f"00000000-0000-4000-8000-00000000020{n}")
               for n in range(3)]
        arms = [Instance.objects.create(compute=source, name=f"re-arm{n}", uuid=f"00000000-0000-4000-8000-00000000021{n}")
                for n in range(2)]

        def check(vm, target_pk):
            if vm.arch == "aarch64":
                raise util.OperationError("runs no aarch64 VMs")

        with patch("instances.jobs.migration_target", side_effect=check) as target_check, \
                patch("computes.reach.wvmInstances") as conn, \
                patch.object(Instance, "proxy", new_callable=lambda: property(lambda vm: MagicMock(instance=MagicMock(
                    XMLDesc=lambda flags: XML.format(name=vm.name, arch="aarch64" if "arm" in vm.name else "x86_64"))))):
            conn.return_value.shares.return_value = True
            reach = Reach(RequestFactory().get("/"))
            refusals = [reach.refusal(vm, target) for vm in vms for target in targets]
            self.assertEqual(target_check.call_count, 2)  # a host pair once
            # a VM of another architecture asks the pair again, and a refusal is kept too
            arm_refusals = [reach.refusal(vm, target) for vm in arms for target in targets]
        self.assertEqual(refusals, [None] * 6)
        self.assertEqual(arm_refusals, ["runs no aarch64 VMs"] * 4)
        self.assertEqual(target_check.call_count, 4)
        self.assertEqual(conn.return_value.shares.call_count, 2)  # a directory of a host pair once

    def test_another_object_of_a_vm_read_before_is_not_read_again(self):
        source = Compute.objects.create(name="rh", hostname="192.0.2.90", login="", password="", type=4)
        target = Compute.objects.create(name="rh-1", hostname="192.0.2.91", login="", password="", type=4)
        Instance.objects.create(compute=source, name="rh-vm", uuid="00000000-0000-4000-8000-000000000501")
        reads = MagicMock(side_effect=lambda flags: XML.format(name="rh-vm", arch="aarch64"))
        with patch("instances.jobs.migration_target") as target_check, patch("computes.reach.wvmInstances") as conn, \
                patch.object(Instance, "proxy", new_callable=lambda: property(lambda vm: MagicMock(
                    instance=MagicMock(XMLDesc=reads), get_arch=MagicMock(side_effect=libvirtError("gone"))))):
            conn.return_value.shares.return_value = True
            reach = Reach(RequestFactory().get("/"))
            first, second = Instance.objects.get(name="rh-vm"), Instance.objects.get(name="rh-vm")
            self.assertEqual([reach.refusal(first, target), reach.refusal(second, target)], [None, None])
        self.assertEqual(reads.call_count, 2)  # live and inactive, once
        self.assertEqual((second.arch, second.domain_type), ("aarch64", "kvm"))
        target_check.assert_called_once()

    def test_a_vm_that_cannot_be_read_is_read_once(self):
        source = Compute.objects.create(name="rg", hostname="192.0.2.80", login="", password="", type=4)
        targets = [Compute.objects.create(name=f"rg-{n}", hostname=f"192.0.2.8{n}", login="", password="", type=4)
                   for n in (1, 2)]
        vm = Instance.objects.create(compute=source, name="rg-vm", uuid="00000000-0000-4000-8000-000000000401")
        lookup = MagicMock(side_effect=libvirtError("Domain not found"))
        with patch("instances.jobs.migration_target") as target_check, \
                patch.object(Instance, "proxy", new_callable=lambda: property(lambda vm: lookup())):
            reach = Reach(RequestFactory().get("/"))
            self.assertEqual([reach.refusal(vm, target) for target in targets], ["Domain not found"] * 2)
        self.assertEqual(lookup.call_count, 1)
        target_check.assert_not_called()

    def test_a_host_whose_pools_cannot_be_read_is_refused_not_raised(self):
        source = Compute.objects.create(name="rf", hostname="192.0.2.70", login="", password="", type=4)
        target = Compute.objects.create(name="rf-1", hostname="192.0.2.71", login="", password="", type=4)
        vm = Instance.objects.create(compute=source, name="rf-vm", uuid="00000000-0000-4000-8000-000000000301")
        with patch("instances.jobs.migration_target"), patch("computes.reach.wvmInstances") as conn, \
                patch.object(Instance, "proxy", new_callable=lambda: property(lambda vm: MagicMock(
                    instance=MagicMock(XMLDesc=lambda flags: XML.format(name=vm.name, arch="x86_64"))))):
            conn.return_value.shares.side_effect = libvirtError("cannot list pools")
            self.assertIn("cannot list pools", Reach(RequestFactory().get("/")).refusal(vm, target))
