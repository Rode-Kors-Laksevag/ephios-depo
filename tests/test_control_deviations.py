from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm

from ephios.core.models import UserProfile
from ephios_depot.dynamic_preferences_registry import DepotDeviationType
from ephios_depot.models import DepotItem, DepotRecord
from ephios_deviations.forms import DeviationForm
from ephios_deviations.models import Deviation, DeviationAttachment, DeviationType
from ephios_deviations.notifications import NewDeviationNotification
from ephios_depot.models import Equipment
from tests.conftest import EquipmentOrderTestCase, missing, url_pk


class ControlDeviationTests(EquipmentOrderTestCase):
    routes = {
        DepotRecord.Flow.CONTROL: "depot:control",
        DepotRecord.Flow.CHECK_IN: "depot:checkin_control",
        DepotRecord.Flow.MAINTENANCE: "depot:maintenance_control",
    }

    def setUp(self):
        super().setUp()
        self.category = DeviationType.objects.get(title="Equipment and materials")

    def url(self, run, equipment=None):
        return reverse(
            f"{self.routes[run.flow]}_deviation",
            args=[url_pk(run), (equipment or self.equipment).pk],
        )

    def report(self, run, equipment=None, **changes):
        return self.client.post(
            self.url(run, equipment),
            {
                "title": "Torn strap",
                "description": "The shoulder strap is torn.",
                "type": self.category.pk,
                "priority": Deviation.Priorities.HIGH,
            }
            | changes,
        )

    def test_a_deviation_is_reported_after_the_depot_type_was_deleted(self):
        DepotDeviationType.get_value().delete()
        self.assertIsNone(DepotDeviationType.get_value())
        other = DeviationType.objects.get(title="Building")
        response = self.report(self.depot_run([]), type=other.pk)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Deviation.objects.get().type, other)

    def test_a_saved_deviation_is_a_pending_deviation_on_the_equipment(self):
        run = self.depot_run([])
        page = self.client.get(self.url(run))
        form = page.context["form"]
        self.assertIs(type(form), DeviationForm)
        self.assertEqual(form.initial["title"], "")
        self.assertEqual(form.initial["type"], self.category.pk)
        self.assertEqual(form.initial["equipment"], self.equipment.pk)
        self.assertTrue(form.fields["equipment"].disabled)
        self.assertIn("packing_plan", form.fields)
        self.assertTemplateUsed(page, "deviations/deviation_form.html")
        self.assertTemplateNotUsed(page, "depot/fragments/equipment_card.html")
        response = self.report(run)
        self.assertRedirects(response, reverse("depot:control", args=[run.pk]))
        deviation = Deviation.objects.get()
        self.assertEqual(deviation.subject, self.equipment)
        self.assertEqual(list(run.linked_deviations()), [deviation])
        self.assertEqual(
            (deviation.title, deviation.priority), ("Torn strap", Deviation.Priorities.HIGH)
        )
        self.assertEqual(deviation.status, Deviation.Statuses.DRAFT)
        self.assertEqual(
            (deviation.submitter, deviation.submitter_email), (self.user, self.user.email)
        )
        control = self.client.get(reverse("depot:control", args=[run.pk]))
        self.assertContains(
            control,
            'class="btn btn-primary text-nowrap flex-fill flex-lg-grow-0"><span class="fas fa-exclamation-circle"',
        )

    def test_a_deviation_carries_the_files_the_form_attached(self):
        run = self.depot_run([])
        response = self.report(
            run, **{"attachments-upload": SimpleUploadedFile("strap.txt", b"photo")}
        )
        self.assertEqual(response.status_code, 302)
        attachment = Deviation.objects.get().comments.get().attachments.get()
        self.assertEqual(attachment.filename, "strap.txt")

    def test_the_report_stays_on_the_preselected_equipment(self):
        run = self.depot_run([])
        outside = Equipment.objects.create(title="Outside", location=self.equipment.location)
        response = self.client.post(
            self.url(run),
            {
                "title": "Torn strap",
                "type": self.category.pk,
                "equipment": outside.pk,
                "description": "The shoulder strap is torn.",
                "priority": Deviation.Priorities.HIGH,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(run.linked_deviations().get().subject, self.equipment)

    def test_each_flow_keeps_deviations_private_until_completion_and_publishes_once(self):
        for flow, route in self.routes.items():
            with self.subTest(flow=flow):
                run = DepotRecord.objects.start_run(self.user, flow, [self.equipment])
                self.assertEqual(self.client.get(self.url(run)).status_code, 200)
                self.assertFalse(run.linked_deviations().exists())
                with mock.patch.object(NewDeviationNotification, "send") as notify:
                    self.assertEqual(self.report(run).status_code, 302)
                    draft = run.linked_deviations().get()
                    self.assertEqual(draft.status, Deviation.Statuses.DRAFT)
                    self.assertFalse(
                        Deviation.objects.viewable_by(self.user).filter(pk=draft.pk).exists()
                    )
                    self.assertEqual(self.client.get(draft.get_absolute_url()).status_code, 404)
                    fields = reverse("deviations:deviation_type_fields", args=[self.category.pk])
                    self.assertEqual(
                        self.client.get(f"{fields}?deviation={draft.pk}").status_code, 404
                    )
                    notify.assert_not_called()
                    summary = reverse(f"{route}_summary", args=[url_pk(run)])
                    with self.captureOnCommitCallbacks(execute=True):
                        self.assertEqual(self.client.post(summary).status_code, 302)
                    draft.refresh_from_db()
                    run.refresh_from_db()
                    self.assertEqual(draft.status, Deviation.Statuses.REPORTED)
                    self.assertIsNotNone(run.completed_at)
                    self.assertTrue(
                        Deviation.objects.viewable_by(self.user).filter(pk=draft.pk).exists()
                    )
                    detail = self.client.get(draft.get_absolute_url())
                    self.assertEqual(
                        detail.context["manage_form"].initial["equipment"], self.equipment.pk
                    )
                    self.assertIn("packing_plan", detail.context["manage_form"].fields)
                    notify.assert_called_once_with(draft, acting_user=self.user)
                    self.assertEqual(self.client.post(summary).status_code, missing(flow))
                    notify.assert_called_once()

    def test_saving_again_updates_the_draft_and_preserves_its_attachments(self):
        for flow in self.routes:
            with self.subTest(flow=flow):
                run = DepotRecord.objects.start_run(self.user, flow, [self.equipment])
                self.report(run, **{"attachments-upload": SimpleUploadedFile("strap.txt", b"photo")})
                draft = run.linked_deviations().get()
                attachment = draft.comments.get().attachments.get()
                form = self.client.get(self.url(run)).context["form"]
                self.assertEqual(form["description"].value(), "The shoulder strap is torn.")
                self.assertEqual(
                    self.report(run, description="Both straps are torn.").status_code, 302
                )
                self.assertEqual(run.linked_deviations().count(), 1)
                draft.refresh_from_db()
                self.assertEqual(draft.description, "Both straps are torn.")
                self.assertEqual(draft.comments.get().attachments.get(), attachment)

    def test_saving_a_draft_preserves_an_existing_published_report_and_its_management(self):
        run = self.depot_run([])
        published = Deviation.objects.create(
            title="Existing report",
            description="Already investigated",
            type=self.category,
            subject=self.equipment,
            submitter=self.user,
            submitter_email=self.user.email,
            status=Deviation.Statuses.IN_PROGRESS,
            assigned_to=self.user,
        )
        run.link_deviation(published, equipment=self.equipment)
        self.assertEqual(self.report(run).status_code, 302)
        draft = run.linked_deviations().exclude(pk=published.pk).get()
        self.assertEqual((draft.title, draft.status), ("Torn strap", Deviation.Statuses.DRAFT))
        published.refresh_from_db()
        self.assertEqual(published.title, "Existing report")
        self.assertEqual(published.description, "Already investigated")
        self.assertEqual(published.status, Deviation.Statuses.IN_PROGRESS)
        self.assertEqual(published.assigned_to, self.user)

    def test_each_flow_confirms_then_deletes_only_the_chosen_deviation(self):
        other = Equipment.objects.create(title="Radio", location=self.equipment.location)
        for flow, route in self.routes.items():
            with self.subTest(flow=flow):
                run = DepotRecord.objects.start_run(self.user, flow, [self.equipment, other])
                self.report(run, **{"attachments-upload": SimpleUploadedFile("strap.txt", b"photo")})
                draft = run.linked_deviations().get()
                attachment = draft.comments.get().attachments.get()
                self.report(run, equipment=other, title="Broken radio")
                other_draft = run.linked_deviations().exclude(pk=draft.pk).get()
                order_url = reverse(f"{route}_order", args=[url_pk(run), self.equipment.pk])
                self.client.post(order_url, {"reason": "Replacement strap"})
                url = self.url(run)
                self.assertContains(self.client.get(url), 'href="?remove=1"')
                confirmation = self.client.get(f"{url}?remove=1")
                self.assertContains(confirmation, "Are you sure")
                self.assertContains(confirmation, "Delete")
                self.assertTrue(run.linked_deviations().filter(pk=draft.pk).exists())
                self.assertEqual(self.client.get(url).status_code, 200)
                self.assertTrue(run.linked_deviations().filter(pk=draft.pk).exists())
                self.assertRedirects(
                    self.client.post(f"{url}?remove=1", {"remove": "1"}),
                    reverse(route, args=[url_pk(run)]),
                )
                self.assertFalse(Deviation.objects.filter(pk=draft.pk).exists())
                self.assertFalse(DeviationAttachment.objects.filter(pk=attachment.pk).exists())
                self.assertEqual(list(run.linked_deviations()), [other_draft])
                run.refresh_from_db()
                self.assertIsNone(run.completed_at)
                self.assertEqual(run.items.count(), 2)
                self.assertEqual([row["id"] for row in run.order_items], [str(self.equipment.pk)])
                self.assertEqual(self.client.post(url, {"remove": "1"}).status_code, 302)
                self.assertEqual(list(run.linked_deviations()), [other_draft])

    def test_a_technician_without_deviation_management_rights_can_delete_their_draft(self):
        member = UserProfile.objects.create(email="checker@example.test", display_name="Checker")
        for permission in (
            "depot.manage_equipment",
            "depot.view_equipment",
        ):
            assign_perm(permission, member)
        self.client.force_login(member)
        for flow in self.routes:
            with self.subTest(flow=flow):
                run = DepotRecord.objects.start_run(member, flow, [self.equipment])
                self.assertEqual(self.report(run).status_code, 302)
                self.assertEqual(self.client.get(f"{self.url(run)}?remove=1").status_code, 200)
                self.assertEqual(self.client.post(self.url(run), {"remove": "1"}).status_code, 302)
                self.assertFalse(run.linked_deviations().exists())

    def test_whoever_may_check_in_can_remove_their_checkin_draft(self):
        member = UserProfile.objects.create(email="owner@example.test", display_name="Owner")
        for permission in ("depot.manage_equipment", "depot.view_equipment"):
            assign_perm(permission, member)
        checkout = DepotRecord.objects.create(user=member, flow=DepotRecord.Flow.CHECK_OUT)
        DepotItem.objects.create(record=checkout, equipment=self.equipment)
        run = DepotRecord.objects.start_run(
            member, DepotRecord.Flow.CHECK_IN, [self.equipment], [checkout.pk]
        )
        self.client.force_login(member)
        self.assertEqual(self.report(run).status_code, 302)
        self.assertEqual(self.client.get(f"{self.url(run)}?remove=1").status_code, 200)
        self.assertEqual(self.client.post(self.url(run), {"remove": "1"}).status_code, 302)
        self.assertFalse(run.linked_deviations().exists())
        self.assertTrue(DepotRecord.objects.filter(pk=run.pk, completed_at=None).exists())

    def test_delete_refuses_another_owner_outside_equipment_and_completed_runs(self):
        other = UserProfile.objects.create(email="other@example.test", is_superuser=True)
        outside = Equipment.objects.create(title="Outside", location=self.equipment.location)
        for flow in self.routes:
            with self.subTest(flow=flow):
                run = DepotRecord.objects.start_run(self.user, flow, [self.equipment])
                self.report(run)
                draft = run.linked_deviations().get()
                self.client.force_login(other)
                self.assertEqual(
                    self.client.get(f"{self.url(run)}?remove=1").status_code, missing(flow)
                )
                self.assertEqual(
                    self.client.post(self.url(run), {"remove": "1"}).status_code, missing(flow)
                )
                self.client.force_login(self.user)
                self.assertEqual(
                    self.client.post(self.url(run, outside), {"remove": "1"}).status_code,
                    missing(flow),
                )
                run.completed_at = timezone.now()
                run.save(update_fields=["completed_at"])
                self.assertEqual(
                    self.client.get(f"{self.url(run)}?remove=1").status_code, missing(flow)
                )
                self.assertEqual(
                    self.client.post(self.url(run), {"remove": "1"}).status_code, missing(flow)
                )
                self.assertTrue(Deviation.objects.filter(pk=draft.pk).exists())

    def test_leaving_each_flow_asks_first_then_discards_it_and_goes_where_the_user_clicked(self):
        other = UserProfile.objects.create(email="other@example.test", is_superuser=True)
        for flow, route in self.routes.items():
            with self.subTest(flow=flow):
                run = DepotRecord.objects.start_run(self.user, flow, [self.equipment])
                self.report(run, **{"attachments-upload": SimpleUploadedFile("strap.txt", b"photo")})
                attachment = run.linked_deviations().get().comments.get().attachments.get()
                page = reverse(route, args=[url_pk(run)])
                order = reverse(f"{route}_order", args=[url_pk(run), self.equipment.pk])
                self.client.post(order, {"reason": "New"})
                back = reverse(
                    "depot:schedule" if flow == DepotRecord.Flow.MAINTENANCE else "depot:overview"
                )
                self.assertContains(self.client.get(page), f'href="?next={back}">Back</a>')
                for step in (page, order, self.url(run)):
                    self.assertContains(
                        self.client.get(step), f'id="control_exit" value="{page}?next="'
                    )
                for step, noun in ((order, "order"), (self.url(run), "deviation")):
                    content = self.client.get(step)
                    self.assertContains(content, f'href="?remove=1">Discard {noun}</a>')
                    self.assertContains(content, "Save order" if noun == "order" else "Submit")
                    self.assertRegex(
                        content.content.decode(),
                        rf'(?s)<a [^>]*>Back</a>\s*<a [^>]*href="\?remove=1">Discard {noun}</a>\s*<(?:button|input) type="submit" class="btn btn-primary float-end"',
                    )
                self.assertRegex(
                    self.client.get(self.url(run)).content.decode(), r"Report deviation\s*</h2>"
                )
                for step, noun, name in (
                    (order, "order", "Akuttsekk"),
                    (self.url(run), "deviation", "Torn strap"),
                ):
                    confirm = self.client.get(f"{step}?remove=1")
                    self.assertRegex(confirm.content.decode(), rf"Delete {noun}\s*</h1>")
                    self.assertNotContains(confirm, '<div class="card mb-3">')
                    self.assertContains(
                        confirm,
                        f'Are you sure you want to delete the order "{name}"?'
                        if noun == "order"
                        else f"Are you sure you want to delete {name}?",
                    )
                    self.assertContains(confirm, f'href="{step}">Back</a>')
                confirmation = self.client.get(f"{page}?next=/events/")
                question = (
                    "Are you sure you want to exit the check in?"
                    if flow == DepotRecord.Flow.CHECK_IN
                    else "Are you sure you want to exit this control?"
                )
                self.assertContains(confirmation, question)
                self.assertContains(confirmation, 'class="btn btn-secondary action-navigate-back"')
                self.assertNotContains(confirmation, '<div class="card mb-3">')
                self.assertTrue(DepotRecord.objects.filter(pk=run.pk).exists())
                self.client.force_login(other)
                self.assertEqual(
                    self.client.post(f"{page}?next=/events/", {"remove": "1"}).status_code,
                    missing(flow),
                )
                self.client.force_login(self.user)
                self.assertTrue(DepotRecord.objects.filter(pk=run.pk).exists())
                self.assertRedirects(
                    self.client.post(f"{page}?next=/events/", {"remove": "1"}),
                    "/events/",
                    fetch_redirect_response=False,
                )
                self.assertFalse(DepotRecord.objects.filter(pk=run.pk).exists())
                self.assertFalse(Deviation.objects.exists())
                self.assertFalse(DeviationAttachment.objects.filter(pk=attachment.pk).exists())

    def test_leaving_a_control_never_redirects_off_the_site(self):
        run = DepotRecord.objects.start_run(self.user, DepotRecord.Flow.CONTROL, [self.equipment])
        page = reverse("depot:control", args=[url_pk(run)])
        response = self.client.post(f"{page}?next=overview", {"remove": "1"})
        self.assertEqual((response.status_code, response["Location"]), (302, "overview"))
        run = DepotRecord.objects.start_run(self.user, DepotRecord.Flow.CONTROL, [self.equipment])
        page = reverse("depot:control", args=[url_pk(run)])
        self.assertRedirects(
            self.client.post(f"{page}?next=https://example.com/", {"remove": "1"}),
            reverse("depot:overview"),
        )
        self.assertFalse(DepotRecord.objects.filter(pk=run.pk).exists())

    def test_deleting_a_check_in_leaves_its_equipment_checked_out(self):
        checkout = DepotRecord.objects.create(user=self.user, flow=DepotRecord.Flow.CHECK_OUT)
        taken = DepotItem.objects.create(record=checkout, equipment=self.equipment)
        run = DepotRecord.objects.start_run(
            self.user, DepotRecord.Flow.CHECK_IN, [self.equipment], [checkout.pk]
        )
        self.report(run)
        self.client.post(reverse("depot:checkin_control", args=[url_pk(run)]), {"remove": "1"})
        self.assertFalse(DepotRecord.objects.filter(pk=run.pk).exists())
        self.assertEqual(list(DepotItem.objects.out()), [taken])
        self.assertIsNone(DepotRecord.objects.get(pk=checkout.pk).completed_at)

    def test_a_completed_run_cannot_be_deleted(self):
        run = self.depot_run([])
        run.completed_at = timezone.now()
        run.save(update_fields=["completed_at"])
        page = reverse("depot:control", args=[url_pk(run)])
        self.assertEqual(self.client.post(page, {"remove": "1"}).status_code, 404)
        self.assertTrue(DepotRecord.objects.filter(pk=run.pk).exists())

    def test_leaving_and_resuming_preserves_drafts_files_and_published_deviations(self):
        run = self.depot_run([])
        self.report(run, **{"attachments-upload": SimpleUploadedFile("strap.txt", b"photo")})
        draft = run.linked_deviations().get()
        attachment = draft.comments.get().attachments.get()
        published = Deviation.objects.create(
            title="Already reported",
            type=self.category,
            submitter=self.user,
            submitter_email=self.user.email,
        )
        run.link_deviation(published, equipment=self.equipment)
        self.assertEqual(self.client.get(reverse("depot:overview")).status_code, 200)
        self.assertRedirects(
            self.client.get(reverse("depot:control_start")),
            reverse("depot:control", args=[url_pk(run)]),
        )
        draft.refresh_from_db()
        self.assertEqual(draft.status, Deviation.Statuses.DRAFT)
        self.assertIn(draft, list(run.linked_deviations()))
        self.assertTrue(DeviationAttachment.objects.filter(pk=attachment.pk).exists())
        self.assertTrue(attachment.file.storage.exists(attachment.file.name))
        self.assertTrue(DepotRecord.objects.filter(pk=run.pk, completed_at=None).exists())
        published.refresh_from_db()
        self.assertIn(published, list(run.linked_deviations()))

    def test_a_report_on_a_completed_control_is_refused(self):
        previous = self.depot_run([])
        previous.completed_at = timezone.now()
        previous.save(update_fields=["completed_at"])
        current = self.depot_run([])
        self.assertEqual(self.report(previous).status_code, 404)
        self.assertFalse(Deviation.objects.exists())
        self.assertFalse(current.linked_deviations().exists())

    def test_a_report_cannot_name_visible_equipment_outside_the_run(self):
        run = self.depot_run([])
        other = Equipment.objects.create(title="Other bag", location=self.equipment.location)
        run.items.update(equipment=other)
        self.assertEqual(self.report(run).status_code, 404)
        self.assertFalse(Deviation.objects.exists())

    def test_every_technician_may_report(self):
        member = UserProfile.objects.create(email="checker@example.test", display_name="Checker")
        assign_perm("depot.manage_equipment", member)
        assign_perm("depot.view_equipment", member)
        run = DepotRecord.objects.create(user=member)
        DepotItem.objects.create(record=run, equipment=self.equipment)
        self.client.force_login(member)
        self.assertContains(
            self.client.get(reverse("depot:control", args=[run.pk])), "Report deviation"
        )
        self.assertEqual(self.report(run).status_code, 302)
