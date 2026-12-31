"""A new VM's firmware and TPM: the choices come from the host's domain
capabilities, UEFI is libvirt's firmware autoselection (Secure Boot with
Microsoft's keys enrolled, as Windows 11 needs) and a TPM is an emulated
TPM 2.0 (swtpm)."""

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from lxml import etree
from vrtManager.connection import wvmConnect
from vrtManager.create import wvmCreate
from vrtManager.create import PCIE_ROOT_PORTS

FULL = """<domainCapabilities><os supported='yes'>
  <enum name='firmware'><value>efi</value></enum>
  <firmwareFeatures supported='yes'>
    <enum name='secureBoot'><value>yes</value><value>no</value></enum>
    <enum name='enrolledKeys'><value>yes</value><value>no</value></enum>
  </firmwareFeatures>
</os><devices><tpm supported='yes'>
  <enum name='model'><value>tpm-tis</value><value>tpm-crb</value></enum>
  <enum name='backendModel'><value>emulator</value><value>external</value></enum>
  <enum name='backendVersion'><value>2.0</value></enum>
</tpm></devices></domainCapabilities>"""

# Secure Boot firmware without Microsoft's keys, and no swtpm
BARE = """<domainCapabilities><os supported='yes'>
  <enum name='firmware'><value>efi</value></enum>
  <firmwareFeatures supported='yes'>
    <enum name='secureBoot'><value>yes</value><value>no</value></enum>
    <enum name='enrolledKeys'><value>no</value></enum>
  </firmwareFeatures>
</os><devices><tpm supported='no'/></devices></domainCapabilities>"""

# only Secure Boot firmware, and a TPM of another machine
SECURE_ONLY = """<domainCapabilities><os supported='yes'>
  <enum name='firmware'><value>efi</value></enum>
  <firmwareFeatures supported='yes'>
    <enum name='secureBoot'><value>yes</value></enum>
    <enum name='enrolledKeys'><value>yes</value></enum>
  </firmwareFeatures>
</os><devices><tpm supported='yes'>
  <enum name='model'><value>tpm-spapr</value></enum>
  <enum name='backendModel'><value>emulator</value></enum>
  <enum name='backendVersion'><value>2.0</value></enum>
</tpm></devices></domainCapabilities>"""

# libvirt before 12.1: no firmwareFeatures, the loaders say whether they do Secure Boot
EARLIER = """<domainCapabilities><os supported='yes'>
  <enum name='firmware'><value>efi</value></enum>
  <loader supported='yes'><enum name='secure'><value>yes</value><value>no</value></enum></loader>
</os></domainCapabilities>"""
EARLIER_PLAIN = """<domainCapabilities><os supported='yes'>
  <enum name='firmware'><value>efi</value></enum>
  <loader supported='yes'/>
</os></domainCapabilities>"""

DOM_CAPS = {"domain": "kvm", "os_support": "yes", "cpu_modes": ["host-model"]}


def host(dom_cap_xml):
    conn = wvmConnect.__new__(wvmConnect)
    conn.get_dom_cap_xml = lambda arch, machine: dom_cap_xml
    return conn


def defined(firmware, tpm_model=None):
    conn = wvmCreate.__new__(wvmCreate)
    conn.wvm = MagicMock()
    with patch.object(wvmCreate, "get_capabilities", return_value={"features": ["acpi"], "os_type": "hvm"}), \
            patch.object(wvmCreate, "get_dom_capabilities", return_value=DOM_CAPS):
        conn.create_instance(name="vm-1", memory=512, vcpu=1, vcpu_mode="host-model",
                             uuid="00000000-0000-4000-8000-0000000000c2", arch="x86_64", machine="q35",
                             firmware=firmware, volumes=[], networks="", nwfilter="", virtio=True,
                             listener_addr="0.0.0.0", add_cdrom="None", add_input="None", tpm_model=tpm_model)
    return etree.fromstring(conn.wvm.defineXML.call_args.args[0])


class HostOffersTests(SimpleTestCase):
    def test_a_host_with_enrolled_keys_and_swtpm_offers_everything(self):
        self.assertEqual(host(FULL).get_firmwares("x86_64", "q35"), ["BIOS", "UEFI", "UEFI Secure Boot"])
        self.assertEqual(host(FULL).get_tpm_model("x86_64", "q35"), "tpm-crb")

    def test_secure_boot_without_microsofts_keys_and_no_swtpm_are_not_offered(self):
        self.assertEqual(host(BARE).get_firmwares("x86_64", "q35"), ["BIOS", "UEFI"])
        self.assertIsNone(host(BARE).get_tpm_model("x86_64", "q35"))

    def test_bios_is_x86_only_and_secure_boot_x86_64_only(self):
        self.assertEqual(host(FULL).get_firmwares("aarch64", "virt"), ["UEFI"])

    def test_uefi_is_offered_only_where_secure_boot_can_be_off(self):
        self.assertEqual(host(SECURE_ONLY).get_firmwares("x86_64", "q35"), ["BIOS", "UEFI Secure Boot"])

    def test_an_earlier_libvirt_offers_what_its_loaders_do(self):
        self.assertEqual(host(EARLIER).get_firmwares("x86_64", "q35"), ["BIOS", "UEFI", "UEFI Secure Boot"])
        self.assertEqual(host(EARLIER_PLAIN).get_firmwares("x86_64", "q35"), ["BIOS", "UEFI"])

    def test_a_machine_without_crb_or_tis_takes_its_own_tpm_model(self):
        self.assertEqual(host(SECURE_ONLY).get_tpm_model("ppc64le", "pseries"), "tpm-spapr")


class DefinitionTests(SimpleTestCase):
    def features(self, tree):
        return {f.get("name"): f.get("enabled") for f in tree.findall("os/firmware/feature")}

    def test_bios_leaves_the_firmware_to_the_machine(self):
        tree = defined("BIOS")
        self.assertIsNone(tree.find("os").get("firmware"))
        self.assertEqual((self.features(tree), tree.find("features/smm")), ({}, None))

    def test_uefi_is_picked_by_libvirt_without_secure_boot(self):
        tree = defined("UEFI")
        self.assertEqual(tree.find("os").get("firmware"), "efi")
        self.assertEqual(self.features(tree), {"secure-boot": "no"})
        self.assertIsNone(tree.find("features/smm"))

    def test_secure_boot_has_microsofts_keys_and_smm(self):
        tree = defined("UEFI Secure Boot")
        self.assertEqual(tree.find("os").get("firmware"), "efi")
        self.assertEqual(self.features(tree), {"secure-boot": "yes", "enrolled-keys": "yes"})
        self.assertEqual(tree.find("features/smm").get("state"), "on")

    def test_a_tpm_is_an_emulated_tpm_2(self):
        self.assertEqual(defined("UEFI").findall("devices/tpm"), [])
        tpm = defined("UEFI Secure Boot", tpm_model="tpm-crb").find("devices/tpm")
        self.assertEqual((tpm.get("model"), tpm.find("backend").get("type"), tpm.find("backend").get("version")),
                         ("tpm-crb", "emulator", "2.0"))


CPU_DOM_CAPS = {"domain": "kvm", "os_support": "no", "cpu_modes": ["host-passthrough", "maximum", "host-model", "custom"],
            "cpu_custom_models": ["Skylake-Server-noTSX-IBRS", "SandyBridge-IBRS"]}


def defined_cpu(vcpu_mode):
    conn = wvmCreate.__new__(wvmCreate)
    conn.wvm = MagicMock()
    with patch.object(wvmCreate, "get_capabilities", return_value={"features": []}), \
            patch.object(wvmCreate, "get_dom_capabilities", return_value=CPU_DOM_CAPS):
        conn.create_instance(name="vm-1", memory=512, vcpu=1, vcpu_mode=vcpu_mode,
                             uuid="00000000-0000-4000-8000-0000000000c1", arch="x86_64", machine="q35",
                             firmware="BIOS", volumes=[], networks="", nwfilter="", virtio=True, listener_addr="0.0.0.0",
                             add_cdrom="None", add_input="None")
    return etree.fromstring(conn.wvm.defineXML.call_args.args[0]).find("cpu")


class CpuModeTests(SimpleTestCase):
    def test_a_mode_is_written_as_the_mode(self):
        for mode in ("host-model", "host-passthrough", "maximum"):
            with self.subTest(mode=mode):
                cpu = defined_cpu(mode)
                self.assertEqual((dict(cpu.attrib), len(cpu)), ({"mode": mode}, 0))

    def test_a_named_model_is_that_model_checked_by_libvirt(self):
        # a name longer than 20 characters too
        cpu = defined_cpu("Skylake-Server-noTSX-IBRS")
        self.assertEqual(dict(cpu.attrib), {"mode": "custom", "match": "exact"})  # no check='none'
        self.assertEqual((cpu.findtext("model"), cpu.find("model").get("fallback")), ("Skylake-Server-noTSX-IBRS", "forbid"))


PORTS_DOM_CAPS = {"domain": "kvm", "os_support": "no", "cpu_modes": ["host-model"], "cpu_custom_models": [],
            "disk_bus": ["virtio", "sata", "scsi"]}


def defined_controllers(machine, arch="x86_64", add_input="None", controller="pci"):
    conn = wvmCreate.__new__(wvmCreate)
    conn.wvm = MagicMock()
    with patch.object(wvmCreate, "get_capabilities", return_value={"features": []}), \
            patch.object(wvmCreate, "get_dom_capabilities", return_value=PORTS_DOM_CAPS):
        conn.create_instance(name="vm-1", memory=512, vcpu=1, vcpu_mode="host-model",
                             uuid="00000000-0000-4000-8000-0000000000c2", arch=arch, machine=machine,
                             firmware="BIOS", volumes=[], networks="default", nwfilter="", virtio=True,
                             listener_addr="0.0.0.0", add_cdrom="None", add_input=add_input)
    domain = etree.fromstring(conn.wvm.defineXML.call_args.args[0])
    return [c.get("model") for c in domain.findall(f"devices/controller[@type='{controller}']")]


class NewVmPortsTests(SimpleTestCase):
    def test_a_new_q35_vm_has_spare_root_ports(self):
        # libvirt puts the VM's devices into these and adds none: the rest are free
        self.assertEqual(defined_controllers("pc-q35-rhel9.8.0"), ["pcie-root"] + ["pcie-root-port"] * PCIE_ROOT_PORTS)

    def test_a_pc_vm_has_none_its_pci_bus_has_slots(self):
        self.assertEqual(defined_controllers("pc-i440fx-rhel7.6.0"), [])

    def test_a_new_arm_virt_vm_has_spare_root_ports(self):
        self.assertEqual(defined_controllers("virt", "aarch64"), ["pcie-root"] + ["pcie-root-port"] * PCIE_ROOT_PORTS)


class NewVmUsbTests(SimpleTestCase):
    def test_a_virt_vm_with_usb_inputs_gets_a_usb_controller(self):
        # libvirt adds none to the virt machine and refuses USB devices without one
        for add_input in ("default", "usb"):
            with self.subTest(add_input):
                self.assertEqual(defined_controllers("virt", "aarch64", add_input=add_input, controller="usb"), ["qemu-xhci"])

    def test_other_inputs_and_machines_leave_the_usb_controller_to_libvirt(self):
        self.assertEqual(defined_controllers("virt", "aarch64", add_input="virtio", controller="usb"), [])
        self.assertEqual(defined_controllers("virt", "aarch64", add_input="None", controller="usb"), [])
        self.assertEqual(defined_controllers("pc-q35-rhel10.2.0", "x86_64", add_input="default", controller="usb"), [])
        # a versioned ARM virt is virt; PowerPC's virtex board and m68k's virt (no PCI) are not
        self.assertEqual(defined_controllers("virt-10.1", "aarch64", add_input="default", controller="usb"), ["qemu-xhci"])
        self.assertEqual(defined_controllers("virtex-ml507", "ppc", add_input="default", controller="usb"), [])
        self.assertEqual(defined_controllers("virt", "m68k", add_input="default", controller="usb"), [])


class NewVmTextTests(SimpleTestCase):
    def test_a_path_a_network_and_a_filter_are_text(self):
        odd = "a'b\"c<d>&e"
        conn = wvmCreate.__new__(wvmCreate)
        conn.wvm = MagicMock()
        conn.get_storage_by_vol_path = MagicMock()
        conn.get_storage_by_vol_path.return_value.XMLDesc.return_value = "<pool type='dir'/>"
        volume = {"path": f"/srv/{odd}/vm.qcow2", "type": "qcow2", "device": "disk", "bus": "virtio", "cache_mode": None,
                  "io_mode": None, "discard_mode": None, "detect_zeroes_mode": None}
        with patch.object(wvmCreate, "get_capabilities", return_value={"features": []}), \
                patch.object(wvmCreate, "get_dom_capabilities", return_value=PORTS_DOM_CAPS):
            conn.create_instance(name="vm-1", memory=512, vcpu=1, vcpu_mode="host-model",
                                 uuid="00000000-0000-4000-8000-0000000000c2", arch="x86_64", machine="pc",
                                 firmware="BIOS", volumes=[volume], networks=odd, nwfilter=odd, virtio=True,
                                 listener_addr="0.0.0.0", add_cdrom="None", add_input="None")
        devices = etree.fromstring(conn.wvm.defineXML.call_args.args[0]).find("devices")
        self.assertEqual(devices.find("disk/source").get("file"), f"/srv/{odd}/vm.qcow2")
        self.assertEqual(devices.find("interface/source").get("network"), odd)
        self.assertEqual(devices.find("interface/filterref").get("filter"), odd)


def defined_crash_devices(machine, panic_model):
    conn = wvmCreate.__new__(wvmCreate)
    conn.wvm = MagicMock()
    with patch.object(wvmCreate, "get_capabilities", return_value={"features": []}), \
            patch.object(wvmCreate, "get_dom_capabilities", return_value=PORTS_DOM_CAPS):
        conn.create_instance(name="vm-1", memory=512, vcpu=1, vcpu_mode="host-model",
                             uuid="00000000-0000-4000-8000-0000000000c3", arch="x86_64", machine=machine,
                             firmware="BIOS", volumes=[], networks="", nwfilter="", virtio=True,
                             listener_addr="0.0.0.0", add_cdrom="None", add_input="None", panic_model=panic_model)
    domain = etree.fromstring(conn.wvm.defineXML.call_args.args[0])
    return domain.findtext("on_crash"), [(d.tag, dict(d.attrib)) for d in domain.xpath("devices/panic | devices/watchdog")]


class CrashDevicesTests(SimpleTestCase):
    """A new VM restarts when its guest crashes or hangs: the guest reports a
    crash through a panic device, a hang through a watchdog it arms."""

    def test_the_host_offers_its_panic_device(self):
        caps = "<domainCapabilities><devices><panic supported='yes'><enum name='model'>{}</enum></panic></devices></domainCapabilities>"
        for models, chosen in (("<value>hyperv</value><value>isa</value>", "isa"), ("<value>pvpanic</value>", "pvpanic"),
                               ("<value>hyperv</value>", None)):
            with self.subTest(models):
                self.assertEqual(host(caps.format(models)).get_panic_model("x86_64", "q35"), chosen)
        self.assertIsNone(host("<domainCapabilities><devices><panic supported='no'/></devices></domainCapabilities>")
                          .get_panic_model("x86_64", "q35"))
        # libvirt that does not tell: x86 has the ISA one, another machine none known
        self.assertEqual(host("<domainCapabilities><devices/></domainCapabilities>").get_panic_model("x86_64", "q35"), "isa")
        self.assertIsNone(host("<domainCapabilities><devices/></domainCapabilities>").get_panic_model("aarch64", "virt"))

    def test_a_new_vm_gets_a_panic_device_and_a_pc_one_a_watchdog(self):
        # q35 has its iTCO watchdog, which libvirt adds with reset
        self.assertEqual(defined_crash_devices("pc-q35-rhel10.2.0", "isa"), ("restart", [("panic", {"model": "isa"})]))
        self.assertEqual(defined_crash_devices("pc-i440fx-rhel7.6.0", "isa"),
                         ("restart", [("panic", {"model": "isa"}), ("watchdog", {"model": "i6300esb", "action": "reset"})]))
        self.assertEqual(defined_crash_devices("pc-q35-rhel10.2.0", None), ("restart", []))
        self.assertEqual(defined_crash_devices("microvm", "isa"), ("restart", [("panic", {"model": "isa"})]))
