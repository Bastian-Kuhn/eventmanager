"""
Regeln der Sektion fuer Touren: Freigabe neuer Touren, Stornobedingungen,
Zahlungserinnerung, Kopie der Tourenleiter-Mails und Foto-Einwilligung.
Ausfuehren: .venv/bin/python -m unittest tests.test_tour_rules (mongomock)
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

import mongoengine
import mongomock
from mongomock.gridfs import enable_gridfs_integration

from application import app, limiter
from application.events.models import Event, EventParticipation, OwnedTicket
from application.models.section import Section
from application.models.user import User
from tests import test_section_isolation as isolation
from tests.test_section_isolation import A


def setUpModule():
    enable_gridfs_integration()
    mongoengine.disconnect()
    mongoengine.connect('test', mongo_client_class=mongomock.MongoClient)


def tearDownModule():
    mongoengine.disconnect()


class TourRulesTest(unittest.TestCase):

    event = staticmethod(isolation.IsolationTest.event)
    user = staticmethod(isolation.IsolationTest.user)
    login = staticmethod(isolation.IsolationTest.login)

    def setUp(self):
        for model in (User, Event, Section):
            model.drop_collection()
        app.redis = mock.MagicMock()
        # Kein Versand, die Mails landen in self.thread
        self.thread = mock.patch('application.modules.email.Thread').start()
        self.addCleanup(mock.patch.stopall)
        limiter.enabled = False
        app.config.update(WTF_CSRF_ENABLED=False, PROPAGATE_EXCEPTIONS=False)
        self.alpha = Section(slug='alpha', name='Alpha', hostnames=['alpha.example.org'],
                             mail_server='smtp.example.org', mail_sender='touren@example.org').save()
        self.tour = self.event('Alphatour', self.alpha)

    def sent_mails(self, func):
        """Fuehrt func aus und gibt die dabei verschickten Mails zurueck"""
        self.thread.reset_mock()
        func()
        return [call.kwargs['args'][1] for call in self.thread.call_args_list]

    def book(self, client, tour, **data):
        return client.post(f'/event/details?event_id={tour.id}', base_url=A, data={
            'comment': '', 'ticket_Teilnahme': '1', 'submit': 'Anmelden', **data})

    def create_tour(self, client):
        return client.post('/create', base_url=A, data={
            'event_name': 'Neue Tour', 'event_teaser': 't', 'event_category': 'None',
            'event_type': 'guided', 'places': '5', 'min_places': '0',
            'start_date': (datetime.now() + timedelta(days=10)).strftime('%Y-%m-%dT%H:%M'),
            'difficulty': 'keine', 'shape': 'keine', 'length_h': '0', 'length_km': '0',
            'altitude_difference': '0', 'tickets-1-name': 'Teilnahme',
            'tickets-1-maximum_tickets': '5', 'tickets-1-price': '10'})

    # Freigabe neuer Touren

    def test_new_tour_waits_for_admin_approval(self):
        self.alpha.update(set__require_event_approval=True)
        attendant = self.user('begleiter@example.org', (self.alpha, {'role': 'attendant'}))
        admin = self.user('admin@example.org', (self.alpha, {'role': 'guide', 'admin': True}))
        member = self.user('member@example.org', (self.alpha, {'role': 'member'}))
        mails = self.sent_mails(lambda: self.create_tour(self.login(attendant, A)))
        tour = Event.objects.get(event_name='Neue Tour')
        self.assertTrue(tour.pending_approval)
        self.assertEqual([x.recipients[0] for x in mails], ['admin@example.org'])

        member_client = self.login(member, A)
        self.assertNotIn('Neue Tour', member_client.get('/', base_url=A).get_data(as_text=True))
        self.assertEqual(member_client.get(f'/event/details?event_id={tour.id}', base_url=A).status_code, 404)
        self.assertIn('Neue Tour', self.login(attendant, A).get('/', base_url=A).get_data(as_text=True))

        admin_client = self.login(admin, A)
        mails = self.sent_mails(lambda: admin_client.post('/event/approve', base_url=A,
                                                     data={'event_id': str(tour.id)}))
        self.assertFalse(Event.objects.get(id=tour.id).pending_approval)
        self.assertEqual([x.recipients[0] for x in mails], ['begleiter@example.org'])
        self.assertIn('Neue Tour', member_client.get('/', base_url=A).get_data(as_text=True))

    def test_only_admins_approve(self):
        Event.objects(id=self.tour.id).update_one(set__pending_approval=True)
        trainer = self.user('trainer@example.org', (self.alpha, {'role': 'guide'}))
        response = self.login(trainer, A).post('/event/approve', base_url=A,
                                               data={'event_id': str(self.tour.id)})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Event.objects.get(id=self.tour.id).pending_approval)

    # Stornobedingungen

    def test_cancellation_terms_must_be_accepted(self):
        self.alpha.update(set__cancellation_terms_text='<p>Storno bis 14 Tage vorher kostenlos</p>')
        member = self.user('member@example.org', (self.alpha, {'role': 'member'}))
        client = self.login(member, A)
        self.assertIn('Storno bis 14 Tage', client.get(f'/event/details?event_id={self.tour.id}',
                                                       base_url=A).get_data(as_text=True))
        self.book(client, self.tour)
        self.assertEqual(Event.objects.get(id=self.tour.id).participations, [])
        self.book(client, self.tour, accept_cancellation_terms='y')
        participation = Event.objects.get(id=self.tour.id).participations[0]
        self.assertIsNotNone(participation.cancellation_terms_accepted)

    # Foto-Einwilligung

    def test_media_consent_button_records_time(self):
        member = self.user('member@example.org', (self.alpha, {'role': 'member'}))
        client = self.login(member, A)
        client.post('/user/profile/media_consent', base_url=A, data={'action': 'accept'})
        member.reload()
        self.assertTrue(member.media_optin)
        self.assertIsNotNone(member.media_optin_date)
        client.post('/user/profile/media_consent', base_url=A, data={'action': 'withdraw'})
        member.reload()
        self.assertFalse(member.media_optin)
        self.assertIsNone(member.media_optin_date)

    def test_media_consent_for_one_tour_at_booking(self):
        member = self.user('member@example.org', (self.alpha, {'role': 'member'}))
        self.book(self.login(member, A), self.tour, media_optin_event='y')
        participation = Event.objects.get(id=self.tour.id).participations[0]
        self.assertIs(participation.media_optin, True)
        self.assertIsNotNone(participation.media_optin_date)

    # Kopie an die Sektion

    def test_guide_mail_copy_goes_to_section_once(self):
        self.alpha.update(set__guide_mail_cc='office@example.org')
        Event.objects(id=self.tour.id).update_one(set__event_owners=[
            self.user('g1@example.org', (self.alpha, {'role': 'guide'})),
            self.user('g2@example.org', (self.alpha, {'role': 'guide'}))])
        member = self.user('member@example.org', (self.alpha, {'role': 'member'}))
        client = self.login(member, A)
        mails = self.sent_mails(lambda: self.book(client, self.tour))
        guide_mails = [x for x in mails if x.recipients[0] in ('g1@example.org', 'g2@example.org')]
        self.assertEqual(len(guide_mails), 2)
        self.assertEqual(sum(x.cc.count('office@example.org') for x in guide_mails), 1)
        self.assertNotIn('office@example.org', [x.recipients[0] for x in mails])

    # Zahlungserinnerung

    @staticmethod
    def remind():
        from application.jobs.payment_reminders import send_payment_reminders  # pylint: disable=import-outside-toplevel
        send_payment_reminders()

    def reminder_tour(self, days, *tickets):
        now = datetime.now()
        booker = User.objects(email='booker@example.org').first() \
            or self.user('booker@example.org', (self.alpha, {'role': 'member'}))
        Event.objects(id=self.tour.id).update_one(
            set__payment_reminder_days=days, set__start_date=now + timedelta(days=3),
            set__participations=[EventParticipation(user=booker, booking_ref='ABC234',
                                                     tickets=list(tickets))])

    def test_reminder_once_for_open_confirmed_tickets(self):
        self.reminder_tour(5, OwnedTicket(ticket_id='a', ticket_name='Teilnahme', confirmed=True),
                           OwnedTicket(ticket_id='b', ticket_name='Teilnahme', confirmed=True,
                                       is_paid=True))
        with app.app_context():
            mails = self.sent_mails(self.remind)
        self.assertEqual([x.recipients[0] for x in mails], ['booker@example.org'])
        self.assertIn('10,00', mails[0].html)
        self.assertIn('https://alpha.example.org/', mails[0].html)
        with app.app_context():
            self.assertEqual(self.sent_mails(self.remind), [])

    def test_no_reminder_before_due_or_when_paid(self):
        self.reminder_tour(2, OwnedTicket(ticket_id='a', ticket_name='Teilnahme', confirmed=True))
        with app.app_context():
            self.assertEqual(self.sent_mails(self.remind), [])
        self.reminder_tour(5, OwnedTicket(ticket_id='a', ticket_name='Teilnahme', confirmed=True,
                                          is_paid=True),
                           OwnedTicket(ticket_id='b', ticket_name='Teilnahme', waitinglist=True))
        with app.app_context():
            self.assertEqual(self.sent_mails(self.remind), [])


if __name__ == '__main__':
    unittest.main()
