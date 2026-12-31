"""On an active VM an edit changes the persistent definition and is pending
until the next start. The edit forms show that definition, so a save does
not post the running VM's value back over a pending change."""

from unittest.mock import PropertyMock, patch
from urllib.parse import unquote

from computes.models import Compute
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from instances.models import Instance
from lxml import html
from vrtManager import util


def disk(dev, cache, serial):
    return {
        "dev": dev, "bus": "virtio", "image": f"{dev}.qcow2", "storage": "default", "path": f"/pool/{dev}.qcow2",
        "format": "qcow2", "backing_file": None, "size": 1 << 30, "used": 1 << 20, "cache": cache, "io": "default",
        "discard": "default", "detect_zeroes": "default", "readonly": False, "shareable": False, "serial": serial,
    }


class PendingEditsTestCase(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("pe-admin", "pe@example.com", "x"))
        compute = Compute.objects.create(name="pe", hostname="127.0.0.1:1", login="root", password="", type=1)
        self.instance = Instance.objects.create(compute=compute, name="pe-vm", uuid="aaaaaaaa-1111-2222-3333-444444444444")

    def page(self, live=(), config=(), nics=((), ()), status=1, tpm_model="tpm-crb", **getters):
        """live and config: disks; nics and getters (get_vcpu=(2, 4)): values of
        the live and the persistent definition; tpm_model: the host's TPM."""
        with patch("instances.models.wvmInstance") as wvm, patch.object(
            Compute, "status", new_callable=PropertyMock, return_value=True
        ):
            proxy = wvm.return_value
            proxy.get_status.return_value = status
            proxy.get_memory.return_value = proxy.get_cur_memory.return_value = 1024
            proxy.get_max_memory.return_value = 4096
            getters = {"get_vcpu": (1, 1), "get_cur_vcpu": (1, 1), "get_title": ("", ""),
                       "get_description": ("", ""), **getters}
            for getter, values in getters.items():
                getattr(proxy, getter).side_effect = lambda config=False, values=values: values[config]
            proxy.get_max_cpus.return_value = [1, 2, 3, 4]
            proxy.get_vcpus.return_value = {}
            for getter in ("get_networks", "get_ifaces", "get_storages", "get_media_devices",
                           "get_snapshot", "get_snapshot_jobs"):
                getattr(proxy, getter).return_value = []
            proxy.get_hostdevs.return_value = ([], [], [])
            proxy.get_disk_devices.side_effect = lambda **kw: config if kw.get("config") else live
            proxy.get_net_devices.side_effect = lambda config=False: [dict(nic) for nic in nics[config]]
            proxy.get_console_type.return_value = "vnc"
            proxy.get_video_models.return_value = ["vga", "virtio"]
            proxy.get_cache_modes.return_value = {"default": "Default", "none": "Disabled"}
            proxy.get_tpm_model.return_value = tpm_model
            response = self.client.get(reverse("instances:instance", args=[self.instance.id]))
        self.assertEqual(response.status_code, 200)
        return html.fromstring(response.content)

    def test_the_disk_edit_form_shows_the_pending_definition(self):
        # running: cache=none and a new disk vdb pending, vda's serial live only
        doc = self.page(
            live=[disk("vda", "default", "live-serial")],
            config=[disk("vda", "none", ""), disk("vdb", "default", "")],
        )
        forms = doc.xpath("//form[@action=$a]", a=reverse("instances:edit_volume", args=[self.instance.id]))
        self.assertEqual([f.xpath("string(.//input[@name='dev']/@value)") for f in forms], ["vda", "vdb"])
        vda = forms[0]
        self.assertEqual(vda.xpath(".//select[@name='vol_cache']/option[@selected]/@value"), ["none"])
        self.assertEqual(vda.xpath("string(.//input[@name='vol_serial']/@value)"), "")

    def test_the_qos_form_shows_the_pending_definition(self):
        nic = {"type": "network", "mac": "52:54:10:00:00:01", "nic": "default", "state": "up", "model": "virtio",
               "ipv4": None, "ipv6": None, "filterref": "", "target": "vnet0", "outbound": [],
               "inbound": {"average": "500", "peak": "0", "burst": "0"}}
        pending = {**nic, "inbound": {"average": "1000", "peak": "0", "burst": "0"}, "outbound": nic["inbound"]}
        doc = self.page(nics=([nic], [pending]))
        # the pending inbound value, and the pending outbound limit has a form
        self.assertEqual(doc.xpath("//input[@name='qos_average']/@value"), ["1000", "500"])
        self.assertEqual(doc.xpath("//form[.//input[@name='qos_average']]//input[@name='qos_direction']/@value"),
                         ["inbound", "outbound"])

    def test_the_page_leaves_the_addresses_to_its_script(self):
        nic = {"type": "network", "mac": "52:54:10:00:00:01", "nic": "default", "state": "up", "model": "virtio",
               "filterref": "", "target": "vnet0", "inbound": [], "outbound": []}
        doc = self.page(nics=([nic], [nic]))
        self.assertEqual(doc.xpath("//*[@data-address-family]/@data-address-family"), ["ipv4", "ipv4", "ipv6"])
        # the header's are those of the VM's NICs, not the guest's own bridges
        self.assertEqual(doc.xpath("//dt[.='IPv4']/following-sibling::dd/@data-address-mac"), ["52:54:10:00:00:01 "])
        self.assertEqual(doc.xpath("//script[contains(@src, 'vm_addresses')]/@data-url"),
                         [reverse("instances:nic_addresses", args=[self.instance.id])])

    def test_the_nics_are_rows_of_one_list_with_their_dialogs(self):
        nic = {"type": "network", "mac": "52:54:10:00:00:01", "nic": "default", "state": "up", "model": "virtio",
               "ipv4": None, "ipv6": None, "filterref": "", "target": "", "inbound": [], "outbound": []}
        nics = [nic, {**nic, "mac": "52:54:10:00:00:02"}]
        doc = self.page(nics=(nics, nics), get_networks=(["default", "isolated"],) * 2, get_ifaces=(["br0"],) * 2)
        rows = doc.xpath("//div[@id='network']//div[contains(@class, 'list-group')]/*")
        # nothing but the rows sits in the list: each row holds its Edit and Add QoS dialogs
        self.assertEqual([row.get("aria-labelledby") for row in rows], ["nic-0", "nic-1"])
        self.assertEqual([len(row.xpath(".//div[contains(@class, 'modal')][@id]")) for row in rows], [2, 2])
        # the Edit dialog picks the source by kind and posts it as before
        (source,) = doc.xpath("//select[@name='net-source-0']")
        self.assertEqual(source.xpath("./optgroup/@label"), ["Networks", "Interfaces"])
        self.assertEqual(source.xpath(".//option/@value"), ["", "net:default", "net:isolated", "iface:br0"])
        # the NIC keeps its source unless another is chosen
        self.assertEqual(source.xpath(".//option[@selected]/text()"), ["default, as it is"])
        self.assertEqual(doc.xpath("//div[@id='editInstanceNetwork0']//input[@name='net-old-mac-0']/@value"), [nic["mac"]])
        self.assertTrue(doc.xpath("//div[@id='editInstanceNetwork0']//button[@name='change_network']"))
        # a stopped network is shown and cannot be chosen: the VM would not start on it
        doc = self.page(nics=(nics, nics), get_networks=(["default", "isolated"],) * 2,
                        get_stopped_networks=(["isolated"],) * 2)
        for select in ("net-source-0", "add-net-network"):
            self.assertEqual([(option.get("value"), option.text) for option in
                              doc.xpath(f"//select[@name='{select}']//option[@disabled]")],
                             [("net:isolated", "isolated (stopped)")])
        # so does one the host's lists do not show, or one whose name is in both
        doc = self.page(nics=([{**nic, "type": "bridge", "nic": "br0"}],) * 2,
                        get_networks=(["br0"],) * 2, get_ifaces=(["br0"],) * 2)
        (source,) = doc.xpath("//select[@name='net-source-0']")
        self.assertEqual(source.xpath(".//option[@selected]/@value"), [""])

    def test_the_disks_are_rows_of_one_list(self):
        disks = [disk("vda", "default", "") | {"used": 1 << 29}, disk("vdb", "default", "") | {"used": (1 << 30) + (1 << 20)}]
        doc = self.page(live=disks, config=disks)
        rows = doc.xpath("//div[@id='disks']//div[contains(@class, 'list-group')]/article[starts-with(@aria-labelledby, 'disk-')]")
        self.assertEqual([row.get("aria-labelledby") for row in rows], ["disk-vda", "disk-vdb"])
        # the used share as a bar, full when a qcow2 file outgrows its capacity
        self.assertEqual(doc.xpath("//div[@id='disks']//div[@role='progressbar']/@aria-valuenow"), ["50", "100"])

    def test_the_disk_edit_dialog_keeps_an_empty_serial_empty(self):
        disks = [disk("vda", "default", None)]
        doc = self.page(live=disks, config=disks)
        # saved untouched, the dialog must not give the disk the serial "None"
        self.assertEqual(doc.xpath("//div[@id='editvol0']//input[@name='vol_serial']/@value"), [""])
        # each switch's label toggles it
        for name in ("vol_readonly", "vol_shareable"):
            (switch,) = doc.xpath("//div[@id='editvol0']//input[@name=$n]", n=name)
            self.assertEqual(doc.xpath("//div[@id='editvol0']//label[@for=$i]", i=switch.get("id"))[0].tag, "label")

    def test_the_add_dialogs_label_their_fields_and_units(self):
        disks = [disk("vda", "default", "")]
        nic = {"type": "network", "mac": "52:54:10:00:00:01", "nic": "default", "state": "up", "model": "virtio",
               "ipv4": None, "ipv6": None, "filterref": "", "target": "", "inbound": [], "outbound": []}
        doc = self.page(live=disks, config=disks, nics=([nic], [nic]), get_networks=(["default"],) * 2,
                        get_ifaces=(["br0"],) * 2, get_storages=(["default"],) * 2)
        # every field of the Add disk, Add network device and bandwidth dialogs has its label
        for dialog in ("addvol", "addInstanceNetwork", "AddQos0"):
            # a radio card's label wraps its radio
            fields = doc.xpath("//div[@id=$d]//*[self::input or self::select][not(@type='hidden' or @type='radio')]",
                               d=dialog)
            self.assertTrue(fields, dialog)
            for field in fields:
                self.assertTrue(doc.xpath("//label[@for=$i]", i=field.get("id") or "-"), (dialog, field.get("name")))
        self.assertEqual(doc.xpath("//div[@id='addvol']//span[@class='input-group-text']/text()"), ["GiB"])
        # Add disk: the source is a radio card, each source's fields a fieldset; the script sets the form's action
        self.assertEqual(doc.xpath("//div[@id='addvol']//input[@name='disk_source']/@value"), ["new", "existing"])
        self.assertEqual(doc.xpath("//div[@id='addvol']//fieldset/@data-kinds"), ["new", "existing"])
        (form,) = doc.xpath("//form[@id='addvol-form']")
        self.assertEqual((form.get("data-new"), form.get("data-existing")),
                         (reverse("instances:add_new_vol", args=[self.instance.id]),
                          reverse("instances:add_existing_vol", args=[self.instance.id])))
        self.assertEqual(doc.xpath("//select[@name='add-net-network']//option/@value"), ["net:default", "iface:br0"])
        self.assertEqual(doc.xpath("//div[@id='AddQos0']//label/text()"),
                         ["Direction", "Average (KiB/s)", "Peak (KiB/s)", "Burst (KiB)"])
        # Move needs a pool other than the disk's own
        for pools, disabled in (([], ["disabled"]), (["default"], ["disabled"]), (["other"], []),
                                (["default", "other"], [])):
            with self.subTest(pools=pools):
                doc = self.page(live=disks, config=disks, get_storages=(pools,) * 2)
                self.assertEqual(doc.xpath("//div[@id='movedisk0']//button[@type='submit']/@disabled"), disabled)

    def test_the_disks_tab_counts_free_pcie_slots_now_and_from_the_next_start(self):
        doc = self.page(get_pcie_slots=((7, 0), (12, 5)))
        (form,) = doc.xpath("//form[@action=$a]", a=reverse("instances:add_pcie_slots", args=[self.instance.id]))
        line = " ".join(form.getparent().xpath("./span")[0].text_content().split())
        self.assertEqual(line, "PCIe slots: 0 free of 7 · 5 free from the next start")
        # a persistent definition without root ports shows the running VM's count only
        doc = self.page(get_pcie_slots=((7, 2), None))
        (form,) = doc.xpath("//form[@action=$a]", a=reverse("instances:add_pcie_slots", args=[self.instance.id]))
        self.assertEqual(" ".join(form.getparent().xpath("./span")[0].text_content().split()), "PCIe slots: 2 free of 7")
        # not a PCIe machine: no line
        doc = self.page(get_pcie_slots=(None, None))
        self.assertFalse(doc.xpath("//form[@action=$a]", a=reverse("instances:add_pcie_slots", args=[self.instance.id])))

    def test_the_disks_tab_frees_unused_space_of_a_running_vm_and_says_when_no_disk_passes_it_on(self):
        url = reverse("instances:fstrim", args=[self.instance.id])
        for discard, said in (("default", "trimming frees no space"), ("unmap", "Free space the guest no longer uses")):
            with self.subTest(discard=discard):
                doc = self.page(live=[{**disk("vda", "default", ""), "discard": discard}])
                (form,) = doc.xpath("//form[@action=$a]", a=url)
                self.assertIn(said, form.getparent().text_content())
                self.assertTrue(form.xpath(".//input[@name='submission_key']/@value"))  # the job needs it
        self.assertFalse(self.page(status=5).xpath("//form[@action=$a]", a=url))  # the agent of a running VM trims

    def test_the_summary_shows_the_screen_of_a_running_or_paused_vm_with_graphics(self):
        screen = "//*[@id='vm-screen']"
        url = reverse("instances:screen", args=[self.instance.id])
        reachable = {"get_console_type": ("vnc", "vnc"), "get_console_socket": (None, None),
                     "get_console_listener_addr": ("0.0.0.0", "0.0.0.0")}
        for status in (1, 3):
            (element,) = self.page(status=status, **reachable).xpath(screen)
            # shown once its script has read a frame; a button that opens the console
            self.assertEqual((element.tag, element.get("hidden"), element.get("data-screen-url")), ("button", "", url))
        caption = "normalize-space(//*[@id='vm-screen']/*[@class='vm-screen-caption'])"
        self.assertEqual(self.page(status=1, **reachable).xpath(caption), "Live Open console")
        self.assertEqual(self.page(status=3, **reachable).xpath(caption), "Suspended Open console")  # its last picture
        self.assertFalse(self.page(status=5, **reachable).xpath(screen))
        # a console the panel cannot open (loopback VNC on a TCP host, SPICE): the screen alone, not a button
        for console in ({**reachable, "get_console_listener_addr": ("127.0.0.1", "127.0.0.1")},
                        {**reachable, "get_console_type": ("spice", "spice")}):
            (element,) = self.page(**console).xpath(screen)
            self.assertEqual((element.tag, element.get("data-window")), ("div", None))
            self.assertNotIn("Open console", element.text_content())

    def test_the_clone_form_lists_the_persistent_devices(self):
        nic = {"type": "network", "mac": "52:54:10:00:00:01", "nic": "default", "state": "up", "model": "virtio",
               "ipv4": None, "ipv6": None, "filterref": "", "target": "", "inbound": [], "outbound": []}
        nics = [nic, {**nic, "mac": "52:54:10:00:00:02"}]
        for status, metadata in ((1, []), (5, ["meta-vda", "meta-vdb"])):
            with self.subTest(status=status):
                # running: vdb is pending the next start
                doc = self.page(live=[disk("vda", "default", "")], config=[disk("vda", "default", ""), disk("vdb", "default", "")],
                                nics=([nic], nics), status=status)
                (form,) = doc.xpath("//form[@action=$a]", a=reverse("instances:clone", args=[self.instance.id]))
                self.assertEqual(form.xpath(".//input[@type='text']/@name"),
                                 ["name", "clone-net-mac-0", "clone-net-mac-1", "disk-vda", "disk-vdb", "clone-title"])
                # the DHCP entry of the clone's name holds one address: only the first NIC guesses it
                self.assertEqual(len(form.xpath(".//button[@id='guess-clone-mac']")), 1)
                # a running or paused VM is copied by a backup, which does not preallocate
                self.assertEqual(form.xpath(".//input[@type='checkbox']/@name"), [*metadata, "clone-start"])

    def test_a_disk_with_a_pending_source_is_not_deleted(self):
        # running: vda is A, its definition for the next start uses B
        with patch("instances.models.wvmInstance") as wvm, patch("instances.views.wvmStorage") as storage:
            proxy = wvm.return_value
            live, pending = disk("vda", "default", ""), {**disk("vda", "default", ""), "path": "/pool/b.qcow2"}
            proxy.get_disk_devices.side_effect = lambda **kw: [pending] if kw.get("config") else [live]
            self.client.post(reverse("instances:delete_vol", args=[self.instance.id]), {"dev": "vda", "path": "/pool/b.qcow2"})
        proxy.detach_disk.assert_not_called()
        storage.return_value.del_volume.assert_not_called()

    def test_the_disk_of_a_saved_state_is_not_deleted(self):
        # the saved state starts with it
        with patch("instances.models.wvmInstance") as wvm, patch("instances.views.wvmStorage") as storage:
            proxy = wvm.return_value
            proxy.get_managed_save_image.return_value = 1
            proxy.get_disk_devices.side_effect = lambda **kw: [disk("vda", "default", "")]
            response = self.client.post(reverse("instances:delete_vol", args=[self.instance.id]), {"dev": "vda", "path": "/pool/vda.qcow2"})
        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)],
                         ["The VM has a saved state; start it or remove the saved state first"])
        proxy.detach_disk.assert_not_called()
        storage.return_value.del_volume.assert_not_called()

    def test_the_options_and_cpu_forms_show_the_pending_definition(self):
        doc = self.page(get_vcpu=(2, 4), get_cur_vcpu=(1, 3), get_title=("old", "new"),
                        get_description=("live text", "pending text"))
        self.assertEqual(doc.xpath("//input[@name='title']/@value"), ["new"])
        self.assertEqual(doc.xpath("//textarea[@name='description']/text()"), ["pending text"])
        self.assertEqual(doc.xpath("//select[@name='vcpu']/option[@selected]/@value"), ["4"])
        self.assertEqual(doc.xpath("//select[@name='cur_vcpu']/option[@selected]/@value"), ["3"])

    def test_the_agent_and_vcpu_hot_plug_forms_show_the_pending_definition(self):
        # running without an agent channel and hot plug, both pending for the next start
        hotplug = {"0": {"enabled": "yes", "hotpluggable": "no", "order": "1"},
                   "1": {"enabled": "yes", "hotpluggable": "yes", "order": "2"}}
        doc = self.page(get_guest_agent=(None, object()), get_vcpus=({}, hotplug))
        # the agent switch shows the pending channel on; flipping it posts off
        self.assertEqual(doc.xpath("//input[@id='guest_agent']/@checked"), ["checked"])
        self.assertEqual(doc.xpath("//input[@name='guest_agent']/@value"), ["False"])
        # the switch shows the pending hot plug on; flipping it posts off
        self.assertEqual(doc.xpath("//input[@id='vcpu_hotplug']/@checked"), ["checked"])
        self.assertEqual(doc.xpath("//input[@name='vcpu_hotplug']/@value"), ["False"])
        self.assertIn("No channel", doc.xpath("string(//form[.//input[@name='guest_agent']])"))

    def test_a_custom_rng_or_crash_action_is_left_to_the_xml_editor(self):
        doc = self.page(get_rng=("custom", "custom"), get_on_crash=("preserve", "preserve"))
        self.assertIsNotNone(doc.xpath("//input[@name='rng']")[0].get("disabled"))
        self.assertEqual(doc.xpath("//input[@name='on_crash']"), [])
        self.assertIn("preserve: change it in the XML editor.", doc.xpath("string(//p[@id='on_crash'])"))
        doc = self.page(get_rng=("virtio", "virtio"), get_on_crash=("restart", "restart"))  # read from the persistent definition
        self.assertEqual(doc.xpath("//input[@name='rng']/@checked"), ["checked"])
        self.assertEqual(doc.xpath("//input[@name='on_crash'][@checked]/@value"), ["restart"])

    def test_a_vm_without_a_panic_device_has_no_crash_action_chosen_yet(self):
        # on_crash acts on a crash the guest reports: without the device, a choice adds it
        with patch("instances.models.Instance.config_crash_devices", new_callable=PropertyMock, return_value=False):
            doc = self.page(get_on_crash=("restart", "restart"))
        self.assertEqual(doc.xpath("//input[@name='on_crash'][@checked]"), [])
        self.assertIn("This VM cannot report a crash or a hang yet", doc.xpath("string(//form[.//input[@name='on_crash']])"))

    def test_the_tpm_switch_is_off_where_it_cannot_change(self):
        tpm = "//input[@name='tpm']"
        doc = self.page(get_tpm=("emulator", "emulator"))
        self.assertEqual((doc.xpath(f"{tpm}/@checked"), doc.xpath(f"{tpm}/@disabled")), (["checked"], []))
        doc = self.page(get_tpm=("custom", "custom"))
        self.assertTrue(doc.xpath(f"{tpm}/@disabled"))
        self.assertIn("change it in the XML editor", doc.xpath("string(//span[@id='tpm-help'])"))
        # no swtpm: none can be added, one the VM has can still go
        doc = self.page(get_tpm=(None, None), tpm_model=None)
        self.assertTrue(doc.xpath(f"{tpm}/@disabled"))
        self.assertIn("install swtpm", doc.xpath("string(//span[@id='tpm-help'])"))
        doc = self.page(get_tpm=("emulator", "emulator"), tpm_model=None)
        self.assertEqual(doc.xpath(f"{tpm}/@disabled"), [])

    def test_the_clone_tab_says_a_clone_gets_a_new_tpm(self):
        self.assertIn("new, empty TPM", self.page(get_tpm=("emulator", "emulator")).xpath("string(//p[@id='clone-tpm'])"))
        for tpm in (None, "custom"):  # a passthrough TPM or one with its own state path comes along
            self.assertEqual(self.page(get_tpm=(tpm, tpm)).xpath("//p[@id='clone-tpm']"), [])

    def test_the_users_tab_shows_each_owner_and_offers_only_new_owners(self):
        from accounts.models import UserInstance

        User = get_user_model()
        owner = User.objects.create_user("pe-owner")
        UserInstance.objects.create(instance=self.instance, user=owner, is_change=True, is_vnc=True)
        User.objects.create_user("pe-new")
        User.objects.create_superuser("pe-admin2", "pe2@example.com", "x")
        doc = self.page()
        (row,) = doc.xpath("//div[@id='users']//li")
        self.assertIn("Change settings · Change console settings", " ".join(row.text_content().split()))
        # Remove and Edit rights come back to the Users tab
        self.assertEqual([unquote(href.split("?next=")[1]) for href in row.xpath(".//a[contains(@class, 'btn')]/@href")],
                         [f"/instances/{self.instance.id}/#users"] * 2)
        # not an owner yet and not an administrator, who can use every VM anyway
        self.assertEqual(doc.xpath("//select[@id='add-owner-user']/option/text()"), ["pe-new"])
        # a search box for a list of every user (searchable_select.js)
        self.assertEqual(doc.xpath("//select[@id='add-owner-user']/@data-searchable"), [""])
        self.assertIn("/static/js/searchable_select.js", doc.xpath("//script/@src"))
        User.objects.filter(username="pe-new").delete()  # no one left to add: the tags field still uses it
        doc = self.page()
        self.assertEqual(doc.xpath("//select[@name='tags']/@data-tags"), [""])
        self.assertIn("/static/js/searchable_select.js", doc.xpath("//script/@src"))

    def test_the_page_has_a_hidden_notice_for_a_host_that_stops_answering(self):
        # instance_status.js shows it while the state poll fails
        (notice,) = self.page().xpath("//div[@id='vm-host-lost']")
        self.assertIn("hidden", notice.attrib)
        self.assertIn("could not be refreshed", notice.text_content())

    def test_a_paused_vm_offers_to_turn_vcpus_on_only(self):
        # unplugging a vCPU needs the guest, which a paused VM does not run
        vcpus = {"0": {"enabled": "yes", "hotpluggable": "no", "order": "1"},
                 "1": {"enabled": "yes", "hotpluggable": "yes", "order": "2"},
                 "2": {"enabled": "no", "hotpluggable": "yes", "order": "3"}}
        for status, off_disabled in ((1, False), (3, True)):
            with self.subTest(status=status):
                doc = self.page(status=status, get_vcpus=(vcpus, vcpus))
                buttons = {b.get("value"): b.get("disabled") is not None
                           for b in doc.xpath("//form[@action=$a]//button[@name='set_vcpu']",
                                              a=reverse("instances:set_vcpu", args=[self.instance.id]))}
                self.assertEqual(buttons, {"False": off_disabled, "True": False})

    def test_buttons_shown_as_disabled_cannot_submit(self):
        # running: the CPU resize, vCPU hot plug, template and disk removal forms wait for a shutdown;
        # the title, description and video model are of the next start, saved at once
        doc = self.page(live=[disk("vda", "default", "")], config=[disk("vda", "default", "")])
        self.assertGreater(len(doc.xpath("//button[@disabled]")), 4)
        shown = doc.xpath("//button[contains(concat(' ', @class, ' '), ' disabled ')]")
        self.assertEqual([b for b in shown if b.get("disabled") is None], [])
        for action, waits in (("resizevm_cpu", True), ("set_vcpu_hotplug", True), ("set_template", True),
                              ("detach_vol", True), ("delete_vol", True),
                              ("change_options", False), ("set_video_model", False)):
            with self.subTest(action):
                (form,) = doc.xpath("//form[@action=$a]", a=reverse(f"instances:{action}", args=[self.instance.id]))
                controls = form.xpath(".//button | .//input[@type='checkbox']")
                self.assertEqual([c.get("disabled") is not None for c in controls], [waits] * len(controls))

    def test_the_xml_editor_shows_the_definition_for_the_next_start(self):
        # static/js/xml_editor.js opens the review dialog on Change, also while the VM runs
        for status in (5, 1):
            with self.subTest(status=status):
                doc = self.page(status=status)
                (button,) = doc.xpath("//form[@id='xml-form']//button[@type='submit']")
                self.assertIsNone(button.get("disabled"))
                self.assertEqual(len(doc.xpath("//div[@id='xml-review']//button[@id='xml-review-save']")), 1)
                self.assertEqual(bool(doc.xpath("//p[@id='xml-next-start']")), status != 5)

    def test_the_boot_video_and_console_forms_show_the_pending_definition(self):
        cd = {"dev": "sda", "image": "pending.iso", "storage": "default", "path": "/pool/pending.iso", "bus": "sata"}
        with patch("instances.models.Instance.config_networks", new_callable=PropertyMock, return_value=[]):
            doc = self.page(
                live=[disk("vda", "default", "")], config=[disk("vda", "default", ""), disk("vdb", "default", "")],
                get_bootmenu=(False, True), get_bootorder=({}, {0: {"type": "file", "dev": "cdrom", "target": "sda"}}),
                get_media_devices=([], [cd]), get_video_model=("vga", "virtio"),
                get_console_listener_addr=("127.0.0.1", "0.0.0.0"), get_console_keymap=("", "de"),
                get_console_passwd=("live-pw", "pending-pw"),
            )
        (boot,) = doc.xpath("//form[@action=$a]", a=reverse("instances:set_bootorder", args=[self.instance.id]))
        # the devices in the order first, in the boot chain; the others below it
        self.assertEqual(boot.xpath(".//li/@data-boot-value"), ["cdrom:sda", "disk:vda", "disk:vdb"])
        self.assertEqual(boot.xpath(".//ol[@id='boot-chain']/li/@data-boot-value"), ["cdrom:sda"])
        # the pending boot menu is on: its switch turns it off, also while the VM runs
        self.assertEqual(doc.xpath("//input[@id='bootmenu']/ancestor::form/@action"),
                         [reverse("instances:unset_bootmenu", args=[self.instance.id])])
        self.assertEqual(doc.xpath("//select[@name='video_model']/option[@selected]/@value"), ["virtio"])
        self.assertEqual(doc.xpath("//select[@name='keymap']/option[@selected]/@value"), ["de"])
        self.assertEqual(doc.xpath("//select[@name='listen_on']/option[@selected]/@value"), ["0.0.0.0"])
        # the pending password is not shown, only that one is set
        self.assertEqual(doc.xpath("//input[@name='password']/@value"), [])
        self.assertIn("A password is set.", doc.xpath("string(//div[@id='vncsettings']//fieldset)"))

    def test_a_boot_order_by_device_type_is_named_and_no_device_is_checked(self):
        doc = self.page(live=[disk("vda", "default", "")], config=[disk("vda", "default", "")],
                        get_bootorder=({}, {0: {"type": "file", "dev": "hd", "target": "disk"},
                                            1: {"type": "file", "dev": "cdrom", "target": "cdrom"}}))
        self.assertIn("by device type: disk, cdrom.", " ".join(doc.xpath("string(//p[@id='boot-chain-empty'])").split()))
        self.assertEqual(doc.xpath("//ol[@id='boot-chain']/li"), [])

    def test_a_boot_order_choice_not_in_the_definition_is_refused(self):
        with patch("instances.models.wvmInstance") as wvm:
            wvm.return_value.set_bootorder.side_effect = util.OperationError("Boot device vdz is not in the definition")
            response = self.client.post(reverse("instances:set_bootorder", args=[self.instance.id]),
                                        {"bootorder": "disk:vda,disk:vdz"})
        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)], ["Boot device vdz is not in the definition"])

    def test_an_empty_boot_order_is_refused(self):
        with patch("instances.models.wvmInstance") as wvm:
            response = self.client.post(reverse("instances:set_bootorder", args=[self.instance.id]), {"bootorder": ""})
        wvm.return_value.set_bootorder.assert_not_called()
        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)], ["Add at least one device to the boot order."])

    def test_an_active_vm_says_its_settings_apply_at_the_next_start(self):
        for status, shown in ((1, True), (3, True), (5, False)):
            with self.subTest(status=status):
                self.assertEqual(bool(self.page(status=status).xpath("//p[@id='next-start-note']")), shown)
