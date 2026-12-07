"""
Events
"""
#pylint: disable=too-few-public-methods, no-member
from functools import wraps
from random import choices
from flask import has_request_context, request
from flask_login import current_user
from redis.exceptions import LockError
from mongoengine.errors import DoesNotExist
from wtforms import StringField
from application import db, app
from application.models.section import SectionQuerySetManager, SectionScoped, in_current_section, \
     section_or_none
from mongoengine.queryset import QuerySetManager
from mongoengine.queryset.visitor import Q


def event_lock(event_id):
    """
    Redis-Lock pro Event. Buchungen und Guide-Aenderungen an den Teilnahmen
    laufen damit nacheinander - MongoEngine speichert Listen oft komplett, so
    wuerden sich parallele Aenderungen sonst gegenseitig ueberschreiben.
    Als Context-Manager wirft er LockError, wenn er nicht binnen 20s frei wird.
    """
    return app.redis.lock(f"event:{event_id}", timeout=30, blocking_timeout=20)


def with_event_lock(view):
    """
    View-Decorator: haelt den Event-Lock (event_id aus dem Request) fuer die
    ganze View. Die View muss das Event selbst laden, dann sieht sie den
    aktuellen Stand.
    """
    @wraps(view)
    def wrapper(*args, **kwargs):
        lock = event_lock(request.values.get('event_id'))
        if not lock.acquire():
            return ("Das Event wird gerade von vielen gleichzeitig bearbeitet. "
                    "Bitte versuche es in ein paar Sekunden erneut."), 503
        try:
            return view(*args, **kwargs)
        finally:
            try:
                lock.release()
            except LockError:
                pass  # Lock nach timeout bereits abgelaufen
    return wrapper

difficulties = [
    ('keine', "Keine"),
    ("sehr leicht", "Sehr Leicht"),
    ("leicht", "Leicht"),
    ("mittel", "Mittel"),
    ("schwer", "Schwer"),
    ("sehr schwer", "sehr Schwer"),
]


class Ticket(db.EmbeddedDocument):
    """
    Tickets to buy with event
    """
    #id = db.StringField()
    name = db.StringField()
    description = db.StringField()
    price = db.FloatField()
    is_extra_ticket = db.BooleanField(default=False)
    maximum_tickets = db.IntField(default=False)

class OwnedTicket(db.EmbeddedDocument):
    """
    Field stored in participation
    """
    ticket_id = db.StringField()
    name_on_ticket = db.StringField()
    email_on_ticket = db.StringField()
    phone_on_ticket = db.StringField()
    comment_on_ticket = db.StringField()
    birthdate_on_ticket = db.DateField()

    ticket_name = db.StringField()
    ticket_comment = db.StringField()
    guide_comment = db.StringField()  # Kommentar nur für Guides sichtbar
    guide = db.StringField()  # Guide Zuordnung

    confirmed = db.BooleanField()
    waitinglist = db.BooleanField()

    is_extra_ticket = db.BooleanField(default=False)
    is_paid = db.BooleanField(default=False)
    is_free = db.BooleanField(default=False)  # Teilnehmer zahlt nichts, gilt als erledigt
    is_transfer = db.BooleanField(default=False)  # Ueberweisung vorgemerkt, noch nicht eingegangen
    custom_price = db.FloatField()  # Individual price override for guides
    # Zusatzticket einer Person: ticket_id des Haupt-Tickets, dessen
    # Personendaten das Zusatzticket automatisch uebernimmt
    main_ticket_id = db.StringField()
    # Antworten dieser Person auf die Zusatzfragen der Tour. Altbuchungen haben
    # sie nur einmal pro Anmeldung in EventParticipation.custom_fields.
    answers = db.ListField(field=db.EmbeddedDocumentField(document_type='CustomField'))

    def take_person_from(self, main_ticket):
        """
        Haengt das Zusatzticket an main_ticket und uebernimmt dessen Personendaten
        """
        self.main_ticket_id = main_ticket.ticket_id
        for field in PERSON_FIELDS:
            setattr(self, field, getattr(main_ticket, field))


PERSON_FIELDS = ('name_on_ticket', 'email_on_ticket', 'phone_on_ticket', 'birthdate_on_ticket')

class EventCost(db.EmbeddedDocument):
    """
    Ausgabe/Kosten eines Events
    """
    name = db.StringField()
    person = db.StringField()  # Empfaenger der Ausgabe
    price = db.FloatField()
    date = db.DateField()
    is_paid = db.BooleanField(default=False)  # Wurde an die Person ausgezahlt

class CustomFieldDefintion(db.EmbeddedDocument):
    """ Extra Questions for Events """
    field_name = db.StringField()

class CustomField(db.EmbeddedDocument):
    """ Extra Questions for Participants"""
    name = db.StringField()
    value = db.StringField()


class EventParticipation(db.EmbeddedDocument):
    """
    Event Participation Entry
    """

    user = db.ReferenceField(document_type='User')
    booking_date = db.DateTimeField()

    custom_fields = db.ListField(field=db.EmbeddedDocumentField(document_type='CustomField'))
    tickets = db.ListField(field=db.EmbeddedDocumentField(document_type='OwnedTicket'))

    comment = db.StringField()

    # Kurze Buchungsnummer, z.B. als Verwendungszweck bei Ueberweisungen.
    # Vergabe ueber new_booking_ref(), fuer Altbestand ueber Event.ensure_booking_refs().
    booking_ref = db.StringField()

    # Ueberschreibt das globale User.media_optin fuer genau dieses Event.
    # None = globalen Wert aus dem Profil verwenden, True/False = bewusst gesetzt.
    media_optin = db.BooleanField()
    # Zeitpunkt der Zustimmung fuer dieses Event (Nachweis)
    media_optin_date = db.DateTimeField()
    # Zeitpunkt, zu dem die Stornobedingungen der Sektion akzeptiert wurden
    cancellation_terms_accepted = db.DateTimeField()
    # Zahlungserinnerung verschickt (siehe jobs/payment_reminders.py)
    payment_reminder_sent = db.DateTimeField()

    # Bucher, wenn sein Konto geloescht wurde: bleibt fuer Abrechnung und
    # Teilnehmerliste stehen (remove_user_references)
    booker_name = db.StringField()
    booker_email = db.StringField()
    booker_phone = db.StringField()

    @property
    def account(self):
        """
        Der buchende User oder None, wenn sein Account geloescht wurde. Die Buchung
        bleibt fuer die Abrechnung erhalten; parti.user wuerde dann DoesNotExist werfen.
        """
        try:
            return self.user
        except DoesNotExist:
            return None

    def ticket_answers(self, ticket, questions):
        """
        Antworten zu ticket auf die Fragen questions als [(Frage, Antwort)],
        bei Altbuchungen die gemeinsamen Antworten der Anmeldung
        """
        given = {x.name: x.value for x in ticket.answers or self.custom_fields}
        return [(x.field_name, given.get(x.field_name, '')) for x in questions]

    meta = {
        'strict': False,
    }

event_types = [
  ('guided', "Von Guide geführt"),
  ('youthguide', "Jugendleiter geführt"),
  ('unguided', "Gemeinschafts Tour"),
  ('notour', "Event/ Termin"),
]

class Event(SectionScoped, db.Document):
    """
    Event Entry
    """
    event_name = db.StringField()
    event_teaser = db.StringField()
    event_type = db.StringField(choices=event_types)
    event_description = db.StringField()
    event_category = db.StringField()
    event_owners = db.ListField(field=db.ReferenceField(document_type='User'))
    places = db.IntField()
    min_places = db.IntField()

    booking_from = db.DateTimeField()
    booking_until = db.DateTimeField()
    start_date = db.DateTimeField()
    end_date = db.DateTimeField()
    hut = db.ReferenceField(document_type='Hut')  # optionale Übernachtungs-Hütte
    hut_rooms = db.ListField(field=db.StringField())  # gewählte Zimmer, leer = alle
    tour_link = db.StringField()
    difficulty = db.StringField(choices=difficulties)
    shape = db.StringField(choices=difficulties)
    length_h = db.StringField()
    length_km = db.StringField()
    altitude_difference = db.StringField()

    custom_fields = db.ListField(field=db.EmbeddedDocumentField(document_type=CustomFieldDefintion))

    participations = db.ListField(field=db.EmbeddedDocumentField(document_type=EventParticipation))
    tickets = db.ListField(field=db.EmbeddedDocumentField(document_type=Ticket))
    costs = db.ListField(field=db.EmbeddedDocumentField(document_type=EventCost))
    
    # Global hidden categories for all users
    hidden_categories = db.ListField(field=db.StringField())

    # Sektion, der der Datensatz gehoert. objects filtert im Request darauf,
    # all_objects nicht (siehe models/section.py)
    section = db.ReferenceField(document_type='Section')
    # Nicht mit den Partnersektionen teilen
    members_only = db.BooleanField(default=False)
    # Neue Tour wartet auf die Freigabe der Admins (Section.require_event_approval)
    pending_approval = db.BooleanField(default=False)
    # Teilnehmer mit offenen Zahlungen bekommen so viele Tage vor Beginn eine Erinnerung, leer = keine
    payment_reminder_days = db.IntField(min_value=1)
    objects = SectionQuerySetManager()
    all_objects = QuerySetManager()

    meta = {
        'strict': False,
        'indexes': ['section', 'participations.booking_ref'],
    }


    @classmethod
    def visible(cls, q_obj=None, **query):
        """
        Touren, die man in der Sektion des Requests sehen und buchen kann: die
        eigenen und die geteilten der Partnersektionen. Verwalten geht nur in
        der eigenen (siehe User.may_manage_event).
        """
        section = section_or_none()
        partners = section.partners() if section is not None else []
        approval = cls.approval_scope(section)
        q_obj = approval & q_obj if q_obj is not None else approval
        if not partners:
            return cls.objects(q_obj, **query)
        scope = Q(section=section.pk) | (Q(section__in=[p.pk for p in partners]) & Q(members_only__ne=True))
        return cls.all_objects(scope & q_obj, **query)

    @staticmethod
    def approval_scope(section):
        """
        Touren, die auf Freigabe warten, sehen nur wer sie verwalten darf:
        Admins und Trainer die der eigenen Sektion, Tourenbegleiter ihre eigenen.
        """
        released = Q(pending_approval__ne=True)
        if not has_request_context() or not current_user.is_authenticated:
            return released
        if current_user.manages_all_events():
            return released | Q(section=section.pk if section is not None else None)
        return released | Q(event_owners=current_user.pk)

    def ticket_price(self, owned):
        """Preis eines gebuchten Tickets: individueller Preis, sonst der der Ticket-Definition"""
        if owned.custom_price is not None:
            return owned.custom_price
        return next((x.price or 0 for x in self.tickets if x.name == owned.ticket_name), 0)

    def shared_from(self):
        """Name der Partnersektion bei einer geteilten Tour, sonst None"""
        if in_current_section(self):
            return None
        return getattr(self.section, 'name', None) or 'einer Partnersektion'

    def owner_section(self):
        """Sektion, der die Tour gehoert (vor der Migration die des Requests)"""
        return self.section if self.section is not None else section_or_none()

    def ensure_booking_refs(self):
        """
        Vergibt allen Teilnahmen ohne Buchungsnummer eine. Bestehende Nummern
        bleiben unveraendert. Unter dem Event-Lock und je Teilnahme als
        atomares Positional-Update, damit kein paralleler Save etwas
        ueberschreibt. Ist der Lock belegt, passiert jetzt nichts: die Nummer
        kommt dann beim naechsten Aufruf.
        """
        if all(parti.booking_ref for parti in self.participations):
            return
        collection = Event._get_collection()
        try:
            with event_lock(self.id):
                for _ in range(len(self.participations)):
                    result = collection.update_one(
                        {'_id': self.id,
                         'participations': {'$elemMatch': {'booking_ref': None}}},
                        {'$set': {'participations.$.booking_ref': new_booking_ref()}},
                    )
                    if not result.modified_count:
                        break
        except LockError:
            return
        self.reload('participations')

    def get_numbers(self):
        """
        Return Stats about event booking
        """
        confirmed = 0
        wait_for_confirm = 0
        waitinglist = 0
        for parti in self.participations:
            for ticket in parti.tickets:
                if ticket.is_extra_ticket:
                    continue
                if ticket.confirmed:
                    confirmed += 1
                elif ticket.waitinglist:
                    waitinglist += 1
                else:
                    wait_for_confirm += 1
        return {
            'total_places' : self.places,
            'confirmed': confirmed,
            'wait_for_confirm': wait_for_confirm,
            'waitlist': waitinglist,
        }

    def free_places(self):
        """
        Freie Plaetze auf der Tour, None wenn die Tour kein Limit hat
        """
        if not self.places:
            return None
        numbers = self.get_numbers()
        return max(self.places - numbers['confirmed'] - numbers['wait_for_confirm'], 0)

    def get_booked_ticket(self, ticket_id, user=False):
        """
        Get Event Particiation by ID
        """
        for parti in self.participations:
            if user:
                if parti.account == user:
                    for ticket in parti.tickets:
                        if ticket.ticket_id == ticket_id:
                            return ticket
            else:
                for ticket in parti.tickets:
                    if ticket.ticket_id == ticket_id:
                        return ticket

    def sync_linked_tickets(self, main_ticket):
        """
        Uebertraegt die Personendaten von main_ticket auf alle daran
        haengenden Zusatztickets. Gibt diese Tickets zurueck.
        """
        linked = [ticket for parti in self.participations for ticket in parti.tickets
                  if ticket.main_ticket_id and ticket.main_ticket_id == main_ticket.ticket_id]
        for ticket in linked:
            ticket.take_person_from(main_ticket)
        return linked

    def get_tickets_of_user(self, user):
        for parti in self.participations:
            if parti.account == user:
                for ticket in parti.tickets:
                    yield ticket

    def get_participation(self, user):
        """
        Return the EventParticipation of the given user, or None.
        """
        for parti in self.participations:
            if parti.account == user:
                return parti
        return None

    def is_over(self, now):
        """
        True wenn das Event beendet ist. end_date hat Vorrang, sonst start_date.
        """
        end = self.end_date or self.start_date
        return bool(end and end < now)

    def is_started(self, now):
        """
        True wenn die Tour begonnen hat (start_date erreicht).
        """
        return bool(self.start_date and self.start_date <= now)

    def delete_ticket(self, ticket_id):
        """
        Delete given Ticket id
        """
        found = False
        last = False
        for parti in self.participations:
            ticket = next((x for x in parti.tickets if x.ticket_id == ticket_id), None)
            if ticket:
                parti.tickets.remove(ticket)
                found = True
                break
        if found:
            if not parti.tickets:
                last = True
                self.participations.remove(parti)
                # Hat der Bucher noch eine zweite Buchung, bleibt die Rueckreferenz
                account = parti.account
                still_booked = any(other.account == account for other in self.participations)
                if account and not still_booked:
                    account.update(pull__event_registrations=self)
        return {
            'found': found,
            'last': last,
            'ticket_id': ticket_id,
        }
                
                


    def get_ticket_stats(self):
        """
        Return Booking Stats of Tickets
        """
        counts = {}
        total = 0
        max_tickets = {x.name: x.maximum_tickets for x in self.tickets}
        for parti in self.participations:
            for ticket in parti.tickets:
                # Warteliste belegt keinen Platz
                if ticket.waitinglist:
                    continue
                total += 1
                counts.setdefault(ticket.ticket_name, 0)
                counts[ticket.ticket_name] += 1
        has_places = {}
        for ticket_name, num in counts.items():
            has_places[ticket_name] = False
            if num < max_tickets.get(ticket_name, 0):
                has_places[ticket_name] = True

        counts['total'] = total
        counts['max'] = max_tickets
        counts['has_places'] = has_places


        return counts



    def __str__(self):
        return self.event_name


# Ohne leicht verwechselbare Zeichen (0/O, 1/I/L), nur Grossbuchstaben und Ziffern
BOOKING_REF_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
BOOKING_REF_LENGTH = 6


def new_booking_ref():
    """
    Neue, eventuebergreifend eindeutige Buchungsnummer, z.B. "K7M3PQ"
    """
    while True:
        ref = ''.join(choices(BOOKING_REF_ALPHABET, k=BOOKING_REF_LENGTH))
        if not Event.all_objects(participations__booking_ref=ref).only('id').first():
            return ref
