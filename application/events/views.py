"""
Login Routes and Handling for Frontend
"""
# pylint: disable=no-member, too-many-locals, too-many-branches, import-error, too-few-public-methods, too-many-statements

from datetime import datetime, timedelta
from types import SimpleNamespace
from dateutil import relativedelta
import math
import re
import uuid
import io, csv
from flask import request, render_template, current_app, \
     flash, redirect, Blueprint, url_for, abort, make_response, jsonify
from flask_login import current_user, login_required
from wtforms import SelectField
from markupsafe import Markup


from mongoengine import Q
from redis.exceptions import LockError
from application.events.models import Event, EventParticipation,\
                             CustomField, CustomFieldDefintion, Ticket, OwnedTicket, EventCost, difficulties, \
                             event_lock, with_event_lock
from application.huts.models import Hut, sync_event_booking, remove_event_booking


def hut_choices():
    """Auswahlliste fuer das Huetten-Feld im Event-Formular (leer = keine)."""
    return [("", "– keine –")] + [(str(h.id), h.name) for h in Hut.objects.order_by('name')]


def hut_rooms_map():
    """
    Zimmer je Huette fuer die Zimmerauswahl im Event-Formular. Das Formular zeigt
    immer nur die Zimmer der gewaehlten Huette, gespeichert wird serverseitig
    ebenfalls nur passend zur Huette gefiltert.
    """
    return [{'id': str(hut.id), 'name': hut.name,
             'rooms': [room for room in hut.rooms if room.name]}
            for hut in Hut.objects.order_by('name')]
from application.models.user import roles
from application.auth.forms import LoginForm
from application import limiter
from application.auth.views import do_login, LOGIN_LIMIT, TFA_PENDING
from application.events.forms import EventForm, EventRegisterForm, EventSearchForm, COMMENT_MAX, \
                                     CUSTOM_FIELD_MAX, TICKET_NAME_MAX, PHONE_MAX, EMAIL_MAX
from application.models.section import Section, current_section, notify_enabled, ref_id, section_or_none
from application.models.user import User
from application.events.models import OwnedTicket, new_booking_ref

from application.models.user import remove_event_references, section_admins
from application.modules.email import send_email
from application.modules.sanitize import csv_safe

roles_dict = dict(roles)


def age(date):
    # Ohne Geburtsdatum kein Alter statt 0
    if not date:
        return ''
    now = datetime.now().date()
    return relativedelta.relativedelta(now, date).years

EVENTS = Blueprint('EVENTS', __name__)

#   . Helpers


def get_categories():
    """
    Return Dict with Categories
    """
    categrories_detailed = {}
    for cat in current_section().event_categories_full:
        categrories_detailed[cat.name.lower()] = {
                                                    'color': cat.color,
                                                    'name': cat.name,
                                                }
    return categrories_detailed

def level_index(level):
    """Stufe 0 bis 5 aus einem Wert von difficulties, unbekannt = None"""
    keys = [x[0] for x in difficulties]
    return keys.index(level) if level in keys else None


def _number(value):
    """Freitext-Zahl huebsch: 1.0 als 1, 2.5 als 2,5, sonst wie eingegeben"""
    text = str(value).strip()
    try:
        number = float(text.replace(',', '.'))
    except ValueError:
        return text
    return str(int(number)) if number.is_integer() else f"{number:g}".replace('.', ',')


def details_overview(event, numbers, free_places, guide_level):
    """Aufbereitete Daten fuer die Detailseite: Kopf, Kacheln, Tickets, Infos"""
    owner_section = event.owner_section()
    category = next((c for c in owner_section.event_categories_full
                     if c.name.lower() == (event.event_category or '')), None)
    start, end = event.start_date, event.end_date
    if start and end and start.date() == end.date():
        when = f"{WEEKDAYS[start.weekday()]}, {start:%d.%m.%Y}, {start:%H:%M} bis {end:%H:%M} Uhr"
    elif start and end:
        when = f"{WEEKDAYS[start.weekday()]}, {start:%d.%m.%Y %H:%M} bis {WEEKDAYS[end.weekday()]}, {end:%d.%m.%Y %H:%M} Uhr"
    elif start:
        when = f"{WEEKDAYS[start.weekday()]}, {start:%d.%m.%Y}, {start:%H:%M} Uhr"
    else:
        when = None

    facts = []
    if free_places is not None:
        facts.append(('fa-ticket-alt', 'Freie Plätze', 'ausgebucht' if free_places <= 0 else str(free_places)))
    facts.append(('fa-users', 'Anmeldungen', str(numbers['confirmed'])))
    if numbers['waitlist']:
        facts.append(('fa-list-ol', 'Warteliste', str(numbers['waitlist'])))
    if event.event_type != 'notour':
        for icon, label, value, unit in (('fa-road', 'Länge', event.length_km, 'km'),
                                         ('fa-level-up-alt', 'Höhenmeter', event.altitude_difference, 'm'),
                                         ('fa-clock', 'Dauer', event.length_h, 'Std.')):
            # Aeltere Touren haben 0 fuer nicht angegeben gespeichert
            if value and _number(value) != '0':
                facts.append((icon, label, f"{_number(value)} {unit}"))

    levels = []
    if event.event_type != 'notour':
        names = dict(difficulties)
        for label, value in (('Technik', event.difficulty), ('Kondition', event.shape)):
            index = level_index(value)
            if index:
                levels.append((label, index, names.get(value, '').capitalize()))

    info = []
    for owner in event.event_owners:
        if isinstance(owner, User):
            role = roles_dict.get(owner.role_in(owner_section), '') or 'Verantwortlich'
            info.append((role, f"{owner.first_name} {owner.last_name}", owner.email))
    if getattr(event, 'hut', None):
        hut = event.hut.name + (f" ({event.hut.region})" if event.hut.region else '')
        info.append(('Hütte', hut, None))
    if event.min_places:
        info.append(('Mindestteilnehmer', str(event.min_places), None))
    if numbers['wait_for_confirm']:
        info.append(('Noch unbestätigt', str(numbers['wait_for_confirm']), None))
    if event.booking_from or event.booking_until:
        span = ' bis '.join(x for x in (
            f"ab {event.booking_from:%d.%m.%Y %H:%M}" if event.booking_from else '',
            f"{event.booking_until:%d.%m.%Y %H:%M}" if event.booking_until else '') if x)
        info.append(('Anmeldung', span.replace('ab  bis', 'bis'), None))

    tickets = [{'name': t.name, 'description': t.description, 'price': t.price or 0,
                'max': t.maximum_tickets, 'extra': t.is_extra_ticket} for t in event.tickets]
    return {'category': category, 'when': when, 'facts': facts, 'levels': levels,
            'info': info, 'tickets': tickets, 'guide_level': guide_level}


WEEKDAYS = ('Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So')


def other_section_member(user, event):
    """Namen der anderen Sektionen, in denen das Konto eine Rolle hat (leer: keine)"""
    own = ref_id(event._data.get('section'))  # pylint: disable=protected-access
    ids = [ref_id(entry._data.get('section')) for entry in getattr(user, 'memberships', None) or []  # pylint: disable=protected-access
           if entry.role and not entry.guest and ref_id(entry._data.get('section')) != own]  # pylint: disable=protected-access
    return [section.name for section in Section.objects(pk__in=ids).order_by('name')] if ids else []


def difficult_to_icon(level, icon_type):
    """
    Format Intod Images
    """
    length = 5
    if icon_type == 1:
        ia = "■"
        ib = "□"
    else:
        ia = "●"
        ib = "○"
    if not level:
        level = 'sehr leicht'
    index = [x[0] for x in difficulties].index(level)

    output = ""
    for i in range(length):
        if i < index:
            output += ia
        else:
            output += ib

    return output

def parse_price(value):
    """
    Betrag aus einem Formular. float() nimmt auch "nan" und "inf", die jede Summe
    in der Abrechnung unbrauchbar machen. Wirft sonst ValueError oder TypeError.
    """
    price = float(value)
    if not math.isfinite(price):
        raise ValueError(value)
    return price

def parse_form_date(value):
    """'YYYY-MM-DD' aus einem Formular -> date, leer oder ungueltig -> None"""
    try:
        return datetime.strptime(value or '', '%Y-%m-%d').date()
    except ValueError:
        return None

def csv_attachment(content, name):
    """CSV-Download. Der Eventname kommt von Nutzern, also nur Zeichen fuer Dateinamen."""
    output = make_response(content)
    filename = re.sub(r'[^\w.-]+', '_', name)
    output.headers.set('Content-Disposition', 'attachment', filename=f"{filename}.csv")
    output.headers["Content-type"] = "text/csv"
    return output

class DictObj:
    """
    Helper to conver dict to object
    """
    def __init__(self, in_dict:dict):
        assert isinstance(in_dict, dict)
        for key, val in in_dict.items():
            if isinstance(val, (list, tuple)):
                setattr(self, key, [DictObj(x) if isinstance(x, dict) else x for x in val])
            else:
                setattr(self, key, DictObj(val) if isinstance(val, dict) else val)
#.
#   . Populate Event Form
def ticket_template():
    """
    Leere Vorlagenzeile fuer "Weiteres Ticket". Jedes Mal neu: populate_obj
    schreibt in die Vorlage, eine geteilte Vorlage traegt sonst das erste
    Ticket des zuletzt geoeffneten Events (samt Haken "Zusatzticket") weiter.
    """
    return DictObj({
                    'name': None,
                    'description': None,
                    'maximum_tickets': 0,
                    'price': 0.0,
                    'is_extra_ticket': False,
                    })

def custom_question_template():
    """ Leere Vorlagenzeile fuer Extra Fragen """
    return DictObj({'field_name': None})

def populate_event_form(form, event):
    """
    Since the Event Form needs some preperations,
    We do this in a central place

    Beware: Donst save event object after this function
    """
    # Add Template Field
    event.custom_fields.insert(0, custom_question_template())
    event.tickets.insert(0, ticket_template())

    form.populate_obj(event)
    return form
#.
#   . save_event_form
# Direkt aus dem Formular uebernommene Felder. Teilnahmen, Kosten und Owner
# duerfen nicht per zusaetzlichem POST-Feld ueberschreibbar sein.
EVENT_FORM_FIELDS = (
    'event_name', 'event_teaser', 'event_type', 'event_description', 'event_category',
    'places', 'min_places', 'difficulty', 'shape',
    'length_h', 'length_km', 'altitude_difference',
)

def has_partner_sections():
    """Hat die Sektion Partner eingetragen? Nur dann gibt es 'Nur fuer Mitglieder'"""
    section = section_or_none()
    return bool(section is not None and section._data.get('partner_sections'))  # pylint: disable=protected-access


def save_event_form(event, form):
    """
    Helper to store Event Object
    """
    form_data = dict(request.form)
    custom_fields = []
    ticket_collector = {}
    for key, value in request.form.items():
        if key.startswith('tickets-0') or key.startswith('custom_fields-0'):
            # skip the hidden templates
            continue
        if key.startswith('custom_fields-') and not key.endswith("csrf_token"):
            if value:
                custom_fields.append(value)
        if key.startswith('tickets-') and not key.endswith("csrf_token"):
            splited = key[8:].split('-')
            group = splited[0]
            name = "-".join(splited[1:])
            if value and name:
                ticket_collector.setdefault(group, {})
                ticket_collector[group][name] = value
    overwrite_max_tickets = False
    if len(ticket_collector) == 1:
        overwrite_max_tickets = request.form['places']

    tickets = []
    for t_data in ticket_collector.values():
        if not t_data.get('name'):
            continue
        maximum = t_data.get('maximum_tickets', 0)
        if overwrite_max_tickets and int(maximum) == 0:
            maximum = overwrite_max_tickets
        tickets.append({'name': t_data['name'], 'price': t_data.get('price', 0),
                        'description': t_data.get('description'),
                        'is_extra_ticket': t_data.get('is_extra_ticket') == 'y',
                        'maximum_tickets': maximum})

    apply_event(event, {
        'fields': {field: form_data[field] for field in EVENT_FORM_FIELDS if field in form_data},
        'members_only': bool(form.members_only.data),
        'add_guide': False,
        'owner_ids': request.form.getlist('owners'),
        'start_date': form.start_date.data,
        'end_date': form.end_date.data,
        'booking_from': form.booking_from.data,
        'booking_until': form.booking_until.data,
        'payment_reminder_days': form.payment_reminder_days.data,
        'hut_id': request.form.get('hut'),
        'hut_rooms': request.form.getlist('hut_rooms'),
        'custom_fields': custom_fields,
        'tickets': tickets,
    })
    return True


def apply_event(event, values):
    """
    Tour aus geprueften Werten speichern, fuer das Formular und die App-API.
    values: fields (EVENT_FORM_FIELDS), members_only, add_guide, owner_ids
    (Webformular, None = Verantwortliche unveraendert), start_date,
    end_date, booking_from, booking_until, hut_id, hut_rooms, custom_fields
    (Fragen als Text) und tickets (dicts wie Ticket).
    """
    for field, value in values['fields'].items():
        if field in EVENT_FORM_FIELDS:
            setattr(event, field, value)

    # Nur mit Partnersektion im Formular, sonst bleibt der alte Wert
    if has_partner_sections():
        event.members_only = bool(values['members_only'])

    if 'payment_reminder_days' in values:
        event.payment_reminder_days = values['payment_reminder_days'] or None

    # Neue Touren warten auf die Admins, wenn die Sektion das verlangt
    section = section_or_none()
    needs_approval = event.pk is None and getattr(section, 'require_event_approval', False) \
        and not current_user.is_admin()
    if needs_approval:
        event.pending_approval = True

    # Webformular: Verantwortliche aus der Auswahl, nur Konten, die es anbietet
    if values.get('owner_ids') is not None:
        allowed = {str(x.id): x for x in owner_choices(event)}
        event.event_owners = [allowed[x] for x in dict.fromkeys(values['owner_ids']) if x in allowed]

    # Wer nicht alle Touren verwaltet, wird immer Verantwortlicher: sonst koennte er
    # die eben angelegte Tour nicht mehr bearbeiten
    if current_user not in event.event_owners and \
            (values['add_guide'] or not current_user.manages_all_events()):
        event.event_owners.append(current_user)


    # Leere Felder bekommen sinnvolle Vorgaben, damit nur der Beginn Pflicht ist
    event.start_date = values['start_date']
    event.end_date = values['end_date'] or event.start_date
    event.booking_from = values['booking_from'] or datetime.now().replace(second=0, microsecond=0)
    event.booking_until = values['booking_until'] or event.start_date


    # Huetten-Referenz aufloesen (Formular liefert die id als String)
    hut_id = values['hut_id']
    event.hut = Hut.objects(id=hut_id).first() if hut_id else None

    # Zimmerauswahl: nur Zimmer der gewaehlten Huette, leere Auswahl = alle Zimmer
    valid_rooms = {r.name for r in event.hut.rooms if r.name} if event.hut else set()
    event.hut_rooms = [r for r in values['hut_rooms'] if r in valid_rooms]

    event.custom_fields = [CustomFieldDefintion(field_name=x) for x in values['custom_fields'] if x]

    event.tickets = []
    for t_data in values['tickets']:
        ticket = Ticket()
        ticket.name = t_data['name']
        try:
            ticket.price = parse_price(t_data.get('price') or 0)
        except (ValueError, TypeError):
            ticket.price = 0
        ticket.description = t_data.get('description')
        ticket.is_extra_ticket = bool(t_data.get('is_extra_ticket'))
        ticket.maximum_tickets = t_data.get('maximum_tickets') or 0
        event.tickets.append(ticket)

    # Gebuchte Tickets folgen dem Haken "Zusatzticket" ihrer Definition, sonst
    # bleiben z.B. Teilnehmer nach einer Korrektur als Zusatzticket einsortiert
    is_extra_by_name = {x.name: x.is_extra_ticket for x in event.tickets}
    for parti in event.participations:
        for owned in parti.tickets:
            if owned.ticket_name in is_extra_by_name:
                owned.is_extra_ticket = is_extra_by_name[owned.ticket_name]

    event.save()
    # Verknüpfte Hüttenbuchung (an-)legen/aktualisieren bzw. entfernen
    sync_event_booking(event)
    if needs_approval:
        notify_approval_needed(event, section)
    return True


def notify_approval_needed(event, section):
    """Neue Tour wartet auf Freigabe: Mail an die Admins der Sektion"""
    try:
        for admin in section_admins(section):
            if admin.email:
                send_email(admin.email, f"Tour wartet auf Freigabe: {event.event_name}",
                           'email/event_approval', user=admin, event=event, creator=current_user)
    except Exception:  # pylint: disable=broad-except
        current_app.logger.exception("Mail zur Tourfreigabe fehlgeschlagen")


@EVENTS.route('/event/approve', methods=['POST'])
@login_required
def page_approve():
    """Admins geben eine wartende Tour frei, die Tourenleiter bekommen Bescheid"""
    event = get_managed_event(request.form.get('event_id'))
    if not current_user.is_admin():
        abort(403)
    if event.pending_approval:
        Event.objects(id=event.id).update_one(set__pending_approval=False)
        try:
            send_guide_mails(f"Tour freigegeben: {event.event_name}", 'email/event_approved',
                             event=event)
        except Exception:  # pylint: disable=broad-except
            current_app.logger.exception("Mail zur freigegebenen Tour fehlgeschlagen")
    flash("Tour ist freigegeben", 'success')
    return redirect(url_for('EVENTS.page_details', event_id=str(event.id)))
#.
#   . Event My Booking Page


# Formularfeld: (Bezeichnung, Hoechstlaenge, Attribut im Ticket)
TICKET_INPUTS = {
    'new_name': ('Der Name', TICKET_NAME_MAX, 'name_on_ticket'),
    'new_email': ('Die E-Mail-Adresse', EMAIL_MAX, 'email_on_ticket'),
    'new_phone': ('Die Handynummer', PHONE_MAX, 'phone_on_ticket'),
    'new_comment': ('Der Kommentar', COMMENT_MAX, 'comment_on_ticket'),
}


def ticket_input_error(ticket=None):
    """
    Fehlertext, wenn eine Ticket-Eingabe zu lang ist. Aeltere lange Werte
    des Tickets duerfen unveraendert mitgespeichert werden.
    """
    for key, (label, limit, attr) in TICKET_INPUTS.items():
        value = request.form.get(key, '')
        if len(value) > limit and value != getattr(ticket, attr, None):
            return f'{label} darf höchstens {limit} Zeichen lang sein'
    return None


CONFIRM_OBJECTION_DAYS = 3


def event_guides(event):
    """Tourenleiter mit Konto, Altbestand kann auf geloeschte User zeigen"""
    return [x for x in event.event_owners if isinstance(x, User) and x.email]


def send_guide_mails(subject, template, **kwargs):
    """
    Mail an jeden Tourenleiter der Tour kwargs['event']. Die CC-Adresse der
    Sektion bekommt eine Kopie der ersten Mail, ohne Tourenleiter die Mail allein.
    """
    event = kwargs['event']
    section = event.owner_section()
    cc = (getattr(section, 'guide_mail_cc', None) or '').strip() or None
    for guide in event_guides(event):
        send_email(guide.email, subject, template, user=guide, cc=cc, **kwargs)
        cc = None
    if cc:
        send_email(cc, subject, template, user=None, **kwargs)


def ticket_status(ticket):
    """Stand eines Tickets fuer die Mails"""
    if ticket.confirmed:
        return 'bestätigt'
    if ticket.waitinglist:
        return 'Warteliste'
    return 'wird geprüft'


def notify_new_booking(event, user, participation):
    """
    Neue Anmeldung: Info an die Tourenleiter, Eingangsbestaetigung an den
    Bucher. Die Buchung steht schon, ein Mailproblem darf sie nicht als Fehler
    erscheinen lassen, sonst bucht der Teilnehmer ein zweites Mal.
    """
    persons = [x for x in participation.tickets if not x.is_extra_ticket] or participation.tickets
    common = {'event': event, 'booker': user, 'participation': participation, 'persons': persons,
              'ticket_status': ticket_status, 'guides': event_guides(event)}
    section = event.owner_section()
    try:
        if notify_enabled(section, 'notify_guide_booking'):
            send_guide_mails(f"Neue Anmeldung: {event.event_name}", 'email/newparticipant', **common)
    except Exception:  # pylint: disable=broad-except
        current_app.logger.exception("Mail zur neuen Anmeldung fehlgeschlagen")
    try:
        if user.email and notify_enabled(section, 'notify_booking_received'):
            send_email(user.email, f"Anmeldung eingegangen: {event.event_name}",
                       'email/booking_received', user=user, **common)
    except Exception:  # pylint: disable=broad-except
        current_app.logger.exception("Eingangsbestaetigung der Anmeldung fehlgeschlagen")


def notify_confirmed(event, ticket, from_waitlist):
    """
    Tourenleiter hat einen Platz bestaetigt: Mail an den Bucher und an die
    E-Mail auf dem Ticket, falls die eine andere ist. Kam der Platz von der
    Warteliste, mit Frist zum Absagen.
    """
    if not notify_enabled(event.owner_section(), 'notify_waitlist' if from_waitlist else 'notify_confirmed'):
        return
    participation = next((x for x in event.participations
                          if any(y.ticket_id == ticket.ticket_id for y in x.tickets)), None)
    booker = participation.account if participation else None
    # E-Mail -> Vorname fuer die Anrede, die Person auf dem Ticket kann jemand anderes sein
    recipients = {}
    for email, name in ((booker.email if booker else None, booker.first_name if booker else ''),
                        (ticket.email_on_ticket, (ticket.name_on_ticket or '').split(' ')[0])):
        if email and '@' in email:
            recipients.setdefault(email.strip().lower(), (email.strip(), name))
    deadline = datetime.now() + timedelta(days=CONFIRM_OBJECTION_DAYS)
    subject = (f"Du bist nachgerückt: {event.event_name}" if from_waitlist
               else f"Anmeldung bestätigt: {event.event_name}")
    try:
        for email, name in recipients.values():
            send_email(email, subject, 'email/booking_confirmed', greeting_name=name, event=event,
                       ticket=ticket, from_waitlist=from_waitlist, guides=event_guides(event),
                       deadline=deadline, days=CONFIRM_OBJECTION_DAYS)
    except Exception:  # pylint: disable=broad-except
        current_app.logger.exception("Mail zur Bestaetigung fehlgeschlagen")


def booking_person(form, slot, first, questions=()):
    """
    Personendaten eines Platzes aus dem Anmeldeformular als (Felder, Fehler).
    Leere Angaben der ersten Person sind die des Buchers, weitere Personen
    brauchen einen Namen, E-Mail und Handy fallen auf den Bucher zurueck.
    Die Zusatzfragen der Tour beantwortet jede Person, ohne eigene Antwort
    gilt custom_<idx> fuer alle (aeltere App und Websites).
    """
    prefix = f"person_{slot['idx']}_{slot['slot']}_" if slot else ''
    value = lambda key: (form.get(prefix + key) or '').strip()  # pylint: disable=unnecessary-lambda-assignment
    label = f"{slot['ticket']}, Person {slot['slot'] + 1}" if slot else ''
    booker = f"{current_user.first_name} {current_user.last_name}"
    is_booker = first and value('name') in ('', booker)
    person = {
        'name_on_ticket': value('name') or (booker if first else ''),
        'email_on_ticket': value('email') or current_user.email,
        'phone_on_ticket': value('phone') or current_user.phone,
        # Ein fremdes Geburtsdatum waere schlimmer als keins
        'birthdate_on_ticket': parse_form_date(value('birthdate'))
                               or (current_user.birthdate if is_booker else None),
    }
    for key, limit, text in (('name', TICKET_NAME_MAX, 'Der Name'), ('email', EMAIL_MAX, 'Die E-Mail-Adresse'),
                             ('phone', PHONE_MAX, 'Die Handynummer')):
        if len(value(key)) > limit:
            return person, f"{text} bei {label} darf höchstens {limit} Zeichen lang sein."
    if not person['name_on_ticket']:
        return person, f"Bitte gib den Namen für {label} an."
    if value('email') and '@' not in value('email'):
        return person, f"Die E-Mail-Adresse bei {label} ist ungültig."
    person['answers'] = []
    for idx, question in enumerate(questions):
        answer = value(f"custom_{idx}") or (form.get(f"custom_{idx}") or '').strip()
        if not answer:
            return person, f"Bitte beantworte bei {label} die Frage „{question.field_name}“."
        if len(answer) > CUSTOM_FIELD_MAX:
            return person, (f"Die Antwort auf „{question.field_name}“ bei {label} darf höchstens "
                            f"{CUSTOM_FIELD_MAX} Zeichen lang sein.")
        person['answers'].append(CustomField(name=question.field_name, value=answer))
    return person, None


@EVENTS.route('/user/change_ticket', methods=['POST'])
@login_required
@with_event_lock
def ajax_mybooking():
    """
    Save Ajax Data for Ticket Changes
    """
    event_id = request.form['event_id']
    new_name = request.form['new_name']
    new_email = request.form['new_email']
    new_phone = request.form['new_phone']
    new_birthdate = request.form['new_birthdate']
    new_comment = request.form['new_comment']
    ticket_id = request.form['ticket_id']
    target_user_id = request.form.get('target_user_id')

    event = Event.visible().get(id=event_id)
    
    # Determine which user's tickets we should be editing
    if current_user.may_manage_event(event) and target_user_id:
        target_user = User.objects.get(id=target_user_id)
        ticket = event.get_booked_ticket(ticket_id, target_user)
    else:
        # Regular user can only edit their own tickets
        ticket = event.get_booked_ticket(ticket_id, current_user)
    
    if ticket:
        error = ticket_input_error(ticket)
        if error:
            return {'msg': 'error', 'error': error}, 400
        ticket.name_on_ticket = new_name
        ticket.phone_on_ticket = new_phone
        ticket.email_on_ticket = new_email
        ticket.birthdate_on_ticket = parse_form_date(new_birthdate)
        ticket.comment_on_ticket = new_comment
        linked = event.sync_linked_tickets(ticket)
        event.save()
        return {'msg': 'success', 'linked_ticket_ids': [x.ticket_id for x in linked]}
    else:
        return {'msg': 'error', 'error': 'Ticket nicht gefunden oder keine Berechtigung'}, 403

@EVENTS.route('/user/add_ticket', methods=['POST'])
@login_required
@with_event_lock
def ajax_add_ticket():
    """
    Add new ticket for a user (Guide only)
    """
    event = Event.objects(id=request.form['event_id']).first()
    if not event or not current_user.may_manage_event(event):
        return {'success': False, 'message': 'Keine Berechtigung'}, 403

    user_id = request.form['user_id']
    ticket_type = request.form['ticket_type']
    new_name = request.form['new_name']
    new_email = request.form['new_email']
    new_phone = request.form['new_phone']
    new_birthdate = request.form['new_birthdate']
    new_comment = request.form['new_comment']
    error = ticket_input_error()
    if error:
        return {'success': False, 'message': error}, 400

    try:
        target_user = User.objects.get(id=user_id)
        
        # Check if ticket type exists
        ticket_definition = None
        for ticket_def in event.tickets:
            if ticket_def.name == ticket_type:
                ticket_definition = ticket_def
                break
                
        if not ticket_definition:
            return {'success': False, 'message': 'Ticket-Typ nicht gefunden'}, 400
        
        # Find or create participation for the target user
        participation = None
        for parti in event.participations:
            if parti.account == target_user:
                participation = parti
                break
                
        if not participation:
            # Create new participation
            participation = EventParticipation()
            participation.user = target_user
            participation.booking_ref = new_booking_ref()
            participation.booking_date = datetime.now()
            participation.custom_fields = []
            participation.tickets = []
            event.participations.append(participation)
        
        # Create new ticket
        new_ticket = OwnedTicket()
        new_ticket.ticket_id = str(uuid.uuid4())
        new_ticket.ticket_name = ticket_type
        new_ticket.name_on_ticket = new_name if new_name else f"{target_user.first_name} {target_user.last_name}"
        new_ticket.email_on_ticket = new_email if new_email else target_user.email
        new_ticket.phone_on_ticket = new_phone if new_phone else target_user.phone
        new_ticket.birthdate_on_ticket = parse_form_date(new_birthdate) or target_user.birthdate
        new_ticket.comment_on_ticket = new_comment
        new_ticket.is_extra_ticket = ticket_definition.is_extra_ticket
        new_ticket.confirmed = False  # Guide needs to confirm
        new_ticket.waitinglist = False
        new_ticket.is_paid = False
        
        participation.tickets.append(new_ticket)
        event.save()
        target_user.add_event(event)
        
        return {'success': True, 'message': 'Ticket erfolgreich hinzugefügt'}
        
    except Exception:
        current_app.logger.exception("Ticket konnte nicht hinzugefuegt werden")
        return {'success': False, 'message': 'Ticket konnte nicht hinzugefügt werden'}, 500

@EVENTS.route('/user/get_data/<event_id>', methods=['GET'])
@login_required
def ajax_ticketdata(event_id):
    """
    Get user data for autocomplete suggestions
    """
    
    query = request.args.get('q', '').lower()
    target_user_id = request.args.get('target_user_id')
    
    event = Event.visible().get(id=event_id)
    
    # Determine which user's tickets to search through
    if current_user.may_manage_event(event) and target_user_id:
        target_user = User.objects.get(id=target_user_id)
        tickets = event.get_tickets_of_user(target_user)
    else:
        tickets = event.get_tickets_of_user(current_user)
        
    merged_data = {
        'name': query,
        'email': '',
        'phone': '',
        'birthdate': ''
    }
    
    for ticket in tickets:
        if query in (ticket.name_on_ticket or '').lower():
            merged_data['name'] = ticket.name_on_ticket
            if not merged_data['email'] and ticket.email_on_ticket:
                merged_data['email'] = ticket.email_on_ticket
            if not merged_data['phone'] and ticket.phone_on_ticket:
                merged_data['phone'] = ticket.phone_on_ticket
            if not merged_data['birthdate'] and ticket.birthdate_on_ticket:
                merged_data['birthdate'] = ticket.birthdate_on_ticket.strftime('%Y-%m-%d')

    return jsonify([merged_data])

@EVENTS.route('/user/booking')
@login_required
def page_mybooking():
    """
    Detail Page for Event
    """
    event_id = request.args.get('event_id')
    user_id = request.args.get('user_id')  # Optional parameter for guides to view other users' bookings
    event = Event.visible().get(id=event_id)
    event.ensure_booking_refs()
    tickets_by_name = {}
    total_cost = 0
    open_cost = 0  # Track unpaid costs
    # Create a mapping of event tickets to get price information
    event_tickets_by_name = {}
    for event_ticket in event.tickets:
        event_tickets_by_name[event_ticket.name] = event_ticket
    
    # Determine which user's booking to show
    target_user = current_user
    if user_id and current_user.may_manage_event(event):
        target_user = User.objects.get(id=user_id)
    
    for parti in event.participations:
        if parti.account == target_user:
            main_names = {x.ticket_id: x.name_on_ticket for x in parti.tickets}
            for ticket in parti.tickets:
                ticket.booking_date = parti.booking_date
                # Zusatzticket, das die Personendaten seines Haupt-Tickets uebernimmt
                ticket.main_name = main_names.get(ticket.main_ticket_id)
                # Add price information to the ticket
                if ticket.custom_price is not None:
                    # Use custom price set by guide
                    ticket.price = ticket.custom_price
                elif ticket.ticket_name in event_tickets_by_name:
                    ticket.price = event_tickets_by_name[ticket.ticket_name].price
                else:
                    ticket.price = 0
                
                # Always add to total cost
                total_cost += ticket.price
                
                # Add to open costs if not paid
                if not ticket.is_paid:
                    open_cost += ticket.price
                    
                tickets_by_name.setdefault(ticket.ticket_name, [])
                tickets_by_name[ticket.ticket_name].append(ticket)

    participation = event.get_participation(target_user)

    context = {
        'event': event,
        'booking_ref': participation.booking_ref if participation else None,
        'terms_accepted': participation.cancellation_terms_accepted if participation else None,
        'tickets_by_name': tickets_by_name,
        'total_cost': total_cost,
        'open_cost': open_cost,
        'target_user': target_user,
        'is_viewing_other_user': target_user != current_user,
        'comment_max': COMMENT_MAX,
        'name_max': TICKET_NAME_MAX,
        'phone_max': PHONE_MAX,
        'email_max': EMAIL_MAX,
    }


    return render_template('user_booking.html', **context)

#.
#   . Event List Page
# Felder, die event_list(_export).html braucht. Von den Teilnahmen nur die
# Ticket-Flags fuer Event.get_numbers().
EVENT_LIST_FIELDS = (
    'event_name', 'event_teaser', 'event_category', 'event_owners', 'places',
    'start_date', 'end_date', 'difficulty', 'shape',
    'length_h', 'length_km', 'altitude_difference',
    'participations.tickets.confirmed', 'participations.tickets.waitinglist',
    'participations.tickets.is_extra_ticket', 'section', 'pending_approval',
)

@EVENTS.route('/', methods=['POST', 'GET'])
def page_list():
    """
    Public Page with Events
    """
    categrories_detailed = get_categories()

    categories = [(None, "Alle")] + [(x, y['name']) \
            for x,y in categrories_detailed.items()]
    mode = 'page'
    context = {}
    now = datetime.now()
    filter_names = []
    filter_expr = {}

    # Post/Redirect/Get: Filter kommen per POST und werden sofort auf eine GET-URL
    # mit Query-Parametern umgeleitet. So loest ein Reload (z.B. nach dem Favoriten-
    # Toggle) keine erneute Formular-Sendung aus ("Daten muessen erneut gesendet werden").
    post_form = EventSearchForm(request.form)
    post_form.filter_category.choices = categories
    if request.method == 'POST' and post_form.validate_on_submit():
        # 'search' markiert ein abgeschicktes Formular, damit ein leerer Filter
        # (z.B. nur "Zukünftige" abgewählt) nicht als Erstaufruf gilt.
        params = {'search': '1'}
        for key in ('filter_name', 'filter_category', 'filter_date'):
            value = request.form.get(key)
            if value and value != 'None':
                params[key] = value
        for key in ('filter_future', 'filter_own', 'export'):
            if request.form.get(key):
                params[key] = 'y'
        return redirect(url_for('EVENTS.page_list', **params))

    # Ab hier ist alles GET; Filter kommen aus request.args
    search_form = EventSearchForm(formdata=request.args if request.args else None)
    search_form.filter_category.choices = categories

    filters = request.args.to_dict()
    search = any(request.args.get(k) for k in
                 ('search', 'filter_name', 'filter_category', 'filter_date', 'filter_own', 'export')) \
             or request.args.get('filter') == 'my_events'

    if request.args.get('filter') == 'my_events':
        filters['filter_own'] = 'y'
        filters['filter_future'] = 'y'
        search_form.filter_own.data = 'y'

    if filters.get('export'):
        mode = 'export'

    filters.setdefault('filter_category', 'None')
    if not search:
        filters['filter_future'] = 'y'
        search_form.filter_future.data = 'y'

    # We need to check this filte
    filter_date = filters.get('filter_date')
    # Kaputtes Datum in der URL: Filter ignorieren statt abstuerzen
    parsed_filter_date = parse_form_date(filter_date)
    if not parsed_filter_date:
        filter_date = None
    filter_future = filters.get('filter_future')



    if filter_name := filters.get('filter_name'):
        filter_expr['event_name__icontains'] = filter_name
        filter_names.append(f"Name enthält: {filter_name}")

    filter_category = filters.get('filter_category')
    if filter_category != "None":
        filter_expr['event_category'] = filter_category
        filter_names.append(f"Kategorie: {dict(categories).get(filter_category, filter_category)}")


    if filter_date:
        # If Date Filteres,
        # Disable future Filter
        filter_future = False
        search_form.filter_future.data = False
        date_start = datetime.combine(parsed_filter_date, datetime.min.time())
        date_end = date_start + timedelta(hours=24)
        filter_expr['start_date__gte'] = date_start
        filter_expr['start_date__lte'] = date_end
        filter_names.append(f"Zeitpunkt: {filter_date}")

    future_q = None
    if filter_future == 'y':
        # Events bleiben auf der Startseite, bis sie beendet sind (end_date).
        # Events ohne end_date fallen auf start_date zurueck.
        future_q = Q(end_date__gte=now) | (Q(end_date=None) & Q(start_date__gte=now))
        #filter_names.append("Zeitpunkt: Zukünftige")

    if future_q is not None:
        events = Event.visible(future_q, **filter_expr).order_by('start_date')
    else:
        events = Event.visible(**filter_expr).order_by('start_date')
    # Nur laden, was die Liste anzeigt - vor allem nicht alle Teilnehmerdaten
    events = events.only(*EVENT_LIST_FIELDS)
    result = []
    if filters.get('filter_own') and current_user.is_authenticated:
        filter_names.append("Angemeldet")
        for event in events:
            if current_user.participate_event(event.id) or \
                current_user in event.event_owners:
                result.append(event)
    else:
        result = events

    # Favoriten oben anpinnen (auch vergangene, ausser bei aktiver Inhalts-Suche)
    favorite_ids = set()
    if current_user.is_authenticated:
        result = list(result)
        favorite_ids = current_user._reference_ids('favorites')  # pylint: disable=protected-access
        fav_events = list(Event.visible(id__in=list(favorite_ids))
                          .only(*EVENT_LIST_FIELDS).order_by('start_date'))
        pinned = [e for e in result if str(e.id) in favorite_ids]
        rest = [e for e in result if str(e.id) not in favorite_ids]
        pinned_ids = {str(e.id) for e in pinned}
        content_filter = bool(filter_name) or (filter_category not in (None, 'None')) \
            or bool(filter_date) or bool(filters.get('filter_own'))
        if not content_filter:
            for fav in fav_events:
                if str(fav.id) not in pinned_ids:
                    pinned.append(fav)
                    pinned_ids.add(str(fav.id))
        result = pinned + rest
    # Geteilte Touren der Partnersektionen: Hinweis und deren Kategorien
    result = list(result)
    section = section_or_none()
    partners = {str(p.pk): p for p in section.partners()} if section is not None else {}
    partner_categories = {}
    for event in result:
        partner = partners.get(ref_id(event._data.get('section')))  # pylint: disable=protected-access
        event.partner_name = partner.name if partner else None
        for cat in partner.event_categories_full if partner else []:
            partner_categories.setdefault(cat.name.lower(), {'color': cat.color, 'name': cat.name})
    context['events'] = result
    context['favorite_ids'] = favorite_ids
    context['render_dificulty'] = difficult_to_icon

    if filter_names:
        context['header'] = f"{', '.join(filter_names)}"
    else:
        context['header'] = "Touren"
    context['event_categories'] = dict(categories)
    context['event_categories_detailed'] = {**partner_categories, **categrories_detailed}
    context['search_form'] = search_form


    if mode == 'page':
        return render_template('event_list.html', **context)
    elif mode == 'export':
        return render_template('event_list_export.html', **context)

@EVENTS.route('/event/favorite', methods=['POST'])
@login_required
def toggle_favorite():
    """
    Tour als Favorit speichern/entfernen
    """
    event_id = request.form.get('event_id')
    event = Event.visible().get(id=event_id)
    is_favorite = current_user.toggle_favorite(event)
    return jsonify({'success': True, 'favorite': is_favorite})
#.
#   . Event Admin Page

def event_populate(event):
    """
    Hepler to have always all needed fields to the event form
    """
    event.custom_fields.insert(0, custom_question_template())
    event.tickets.insert(0, ticket_template())

    return event

# Rollen, die Verantwortliche einer Tour sein koennen (dazu die Admins)
OWNER_ROLES = ('guide', 'youthguide', 'attendant')


def owner_choices(event):
    """
    Konten, die als Verantwortliche der Tour waehlbar sind: Trainer, Jugendleiter,
    Tourenbegleiter und Admins der Sektion, dazu die bisherigen Verantwortlichen.
    Nach Namen sortiert.
    """
    section = section_or_none()
    role_or_admin = {'$or': [{'role': {'$in': list(OWNER_ROLES)}}, {'admin': True}]}
    if section is not None and section.pk is not None:
        raw = {'memberships': {'$elemMatch': {'section': section.pk, **role_or_admin}}}
    else:
        raw = role_or_admin  # vor der Migration: Altfelder role/admin
    users = {str(x.id): x for x in User.objects(disabled__ne=True, __raw__=raw)}
    for owner in (event.event_owners if event is not None else []):
        if isinstance(owner, User):
            users.setdefault(str(owner.id), owner)
    return sorted(users.values(), key=lambda x: (f"{x.first_name} {x.last_name}".lower(), x.email))


def owner_context(event):
    """Auswahl der Verantwortlichen fuer event_form.html"""
    if request.form:
        selected = request.form.getlist('owners')
    elif event is not None and event.pk is not None:
        selected = [str(x.id) for x in event.event_owners if isinstance(x, User)]
    else:
        selected = []
    forced = not current_user.manages_all_events()
    if forced:
        selected.append(str(current_user.id))
    selected = set(selected)
    # Eingetragene zuerst, bei vielen Guides sind sie sonst in der Liste versteckt
    choices = sorted(owner_choices(event), key=lambda x: str(x.id) not in selected)
    return {'owner_choices': choices, 'selected_owners': selected, 'owner_forced': forced}


def get_managed_event(event_id):
    """
    Tour laden, die der angemeldete User verwalten darf, sonst 403.
    Trainer und Tourenbegleiter verwalten nur ihre eigenen Touren.
    """
    event = Event.objects(id=event_id).first()
    if not event or not current_user.may_manage_event(event):
        abort(403)
    return event

@EVENTS.route('/event/admin', methods=['GET', 'POST'])
@login_required
def page_admin():
    """
    Admin Page
    """
    event_id = request.args.get('event_id')
    event = get_managed_event(event_id)

    extra_categories = [(x.name.lower(), x.name) for x in current_section().event_categories_full]
    categories = [(None, "Keine")] + extra_categories

    if request.form:
        form = EventForm(request.form)
        form.event_category.choices = categories
        form.hut.choices = hut_choices()
    else:
        event = event_populate(event)

        form = EventForm(obj=event)
        form.event_category.choices = categories
        form.hut.choices = hut_choices()
        form.hut.data = str(event.hut.id) if event.hut else ""
        form = populate_event_form(form, event)
    if form.validate_on_submit():
        save_event_form(event, form)
        flash("Event wurde aktualisiert", 'info')
        return redirect(url_for('EVENTS.page_details', event_id=event_id))

    if form.errors:
        print(form.errors, flush=True)
        flash("Bitte behebe die angezeigten Fehler in den Feldern", 'danger')

    context = {
        'form': form,
        'huts': hut_rooms_map(),
        'show_members_only': has_partner_sections(),
        'selected_rooms': request.form.getlist('hut_rooms') if request.form
                          else list(event.hut_rooms or []),
    }

    context['event'] = event
    context.update(owner_context(event))
    return render_template('event_form.html', **context)
#.
#   . Event Delete
@EVENTS.route('/event/delete', methods=['POST'])
@login_required
def page_delete():
    """
    Event endgueltig loeschen (inkl. Anmeldungen und Huettenbuchung)
    """
    event = get_managed_event(request.form['event_id'])
    event_name = event.event_name

    # Rueckreferenzen auf den Usern entfernen, sonst zeigen sie auf ein
    # geloeschtes Event und das Dereferenzieren knallt spaeter.
    remove_event_references(event)
    remove_event_booking(event)
    event.delete()

    flash(f"Event \"{event_name}\" wurde gelöscht", 'info')
    return redirect(url_for('EVENTS.page_list'))

#.
#   . Event Participation list  Page


@EVENTS.route('/event/change_participants', methods=['POST'])
@login_required
@with_event_lock
def change_participation():
    """
    Helper
    """
    job = request.form['job']
    ticket_id = request.form['ticket_id']
    event_id = request.form['event_id']

    event = get_managed_event(event_id)
    ticket = event.get_booked_ticket(ticket_id)
    if not ticket:
        return {'success': False, 'message': 'Ticket nicht gefunden'}, 404

    return participant_job(event, ticket, job, request.form)


def participant_job(event, ticket, job, values):
    """
    Tourenleiter aendert ein gebuchtes Ticket (Web und App-API): confirm,
    waitlist, update_guide_comment, update_guide oder delete. Speichert das
    Event und schickt beim Bestaetigen die Mail.
    """
    ticket_id = ticket.ticket_id
    response = {}
    # Mail nur beim Wechsel auf bestaetigt, nicht fuer Zusatztickets
    notify = job == 'confirm' and not ticket.confirmed and not ticket.is_extra_ticket
    from_waitlist = bool(ticket.waitinglist)

    if job == 'confirm':
        ticket.confirmed = True
        ticket.waitinglist = False
    elif job == 'waitlist':
        ticket.waitinglist = True
        ticket.confirmed = False
    elif job == 'update_guide_comment':
        guide_comment = values.get('guide_comment', '')
        ticket.guide_comment = guide_comment
        response = {'success': True, 'ticket_id': ticket_id, 'guide_comment': guide_comment}
    elif job == 'update_guide':
        guide = values.get('guide', '')
        ticket.guide = guide
        response = {'success': True, 'ticket_id': ticket_id, 'guide': guide}
    elif job == 'delete':
        response = event.delete_ticket(ticket_id)

    event.save()
    if notify:
        notify_confirmed(event, ticket, from_waitlist)

    return response


@EVENTS.route('/event/manage_hidden_categories', methods=['POST'])
@login_required
def manage_hidden_categories():
    """
    Manage global hidden categories
    """
    event = get_managed_event(request.form.get('event_id'))
    action = request.form.get('action')
    category = request.form.get('category')

    try:
        # Initialize hidden_categories if it doesn't exist
        if not event.hidden_categories:
            event.hidden_categories = []
        
        if action == 'hide_category':
            if category and category not in event.hidden_categories:
                event.hidden_categories.append(category)
        elif action == 'show_category':
            if category and category in event.hidden_categories:
                event.hidden_categories.remove(category)
        elif action == 'hide_all_categories':
            # Get all available categories from extra tickets
            from collections import defaultdict
            extra_tickets = defaultdict(list)
            for parti in event.participations:
                for ticket in parti.tickets:
                    if ticket.is_extra_ticket:
                        extra_tickets[ticket.ticket_name].append(ticket)
            event.hidden_categories = list(extra_tickets.keys())
        elif action == 'show_all_categories':
            event.hidden_categories = []
        
        event.save()
        
        return jsonify({'success': True, 'hidden_categories': event.hidden_categories})
        
    except Exception:
        current_app.logger.exception("Kategorien konnten nicht gespeichert werden")
        return jsonify({'success': False, 'error': 'Speichern fehlgeschlagen'})


@EVENTS.route('/event/get_hidden_categories', methods=['GET'])
def get_hidden_categories():
    """
    Get global hidden categories
    """
    if not current_user.is_authenticated:
        return jsonify({'success': False, 'error': 'Not authenticated'})

    event_id = request.args.get('event_id')
    
    try:
        event = Event.objects.get(id=event_id)
        
        # Get global hidden categories
        hidden_categories = event.hidden_categories if event.hidden_categories else []
        
        return jsonify({'success': True, 'hidden_categories': hidden_categories})
        
    except Exception:
        current_app.logger.exception("Kategorien konnten nicht gelesen werden")
        return jsonify({'success': False, 'error': 'Laden fehlgeschlagen'})


def deleted_booker(parti):
    """
    Platzhalter fuer eine Buchung, deren Account geloescht wurde. Name und
    Kontakt kommen aus der Buchung, Altbestand ohne diese Daten zeigt
    "Gelöschter Account".
    """
    if parti.booker_name:
        first, last = parti.booker_name, "(Konto gelöscht)"
    else:
        first, last = "Gelöschter", "Account"
    return SimpleNamespace(id=parti.to_mongo().get('user'), first_name=first, last_name=last,
                           role=None, phone=parti.booker_phone, email=parti.booker_email, birthdate=None,
                           media_optin=False, media_optin_date=None, data_optin=False)


def get_participants(event):
    """
    Get List of Participants
    """
    bookings = {
        'confirmed' : [],
        'waitinglist' : [],
        'unconfirmed' : [],
    }
    tickets_by_name = {}
    for event_ticket in event.tickets:
        tickets_by_name[event_ticket.name] = event_ticket
    for parti in event.participations:
        for ticket in parti.tickets:
            what = 'unconfirmed'
            if ticket.confirmed:
                what = 'confirmed'
            elif ticket.waitinglist:
                what = 'waitinglist'

            # Der Ticket-Typ kann nach der Buchung umbenannt oder entfernt worden sein
            ticket_def = tickets_by_name.get(ticket.ticket_name)
            if not ticket.is_paid and ticket_def and ticket_def.price == 0:
                ticket.is_paid = True

            extra_questions = parti.ticket_answers(ticket, event.custom_fields)

            booker = parti.account or deleted_booker(parti)
            bucher = f"{booker.first_name} {booker.last_name}"
            if ticket.name_on_ticket != bucher:
                role = 'Unbekannt'
            elif booker.role:
                role = roles_dict[booker.role]
            elif other := other_section_member(booker, event):
                role = f"Mitglied anderer Sektion ({', '.join(other)})"
            else:
                role = "Nicht überprüft"

            ticket_by_name_price = 0
            if ticket.ticket_name in tickets_by_name:
                ticket_by_name_price = tickets_by_name[ticket.ticket_name].price

            bookings[what].append({
                'id': ticket.ticket_id,
                'ticket_owner': ticket.name_on_ticket,
                'is_extra_ticket': ticket.is_extra_ticket,
                'main_ticket_id': ticket.main_ticket_id,
                'booking_date': parti.booking_date,
                'is_paid': ticket.is_paid,
                'is_free': getattr(ticket, 'is_free', False),
                'is_transfer': getattr(ticket, 'is_transfer', False),
                'price': ticket.custom_price if (hasattr(ticket, 'custom_price') and ticket.custom_price is not None) else ticket_by_name_price,
                'ticket_info': {
                    'name': ticket.ticket_name,
                    'bucher': bucher,
                    'bucher_user_id': str(booker.id),
                    'booking_ref': parti.booking_ref,
                    'telefon': ticket.phone_on_ticket if ticket.phone_on_ticket else booker.phone,
                    'email': ticket.email_on_ticket if ticket.email_on_ticket else booker.email,
                    # Abweichung fuer diese Tour (Profil oder Buchung einer geteilten Tour)
                    'media_optin': booker.media_optin if parti.media_optin is None else parti.media_optin,
                    'media_optin_date': booker.media_optin_date if parti.media_optin is None
                                        else parti.media_optin_date,
                    'cancellation_terms_accepted': parti.cancellation_terms_accepted,
                    'data_optin': booker.data_optin,
                    'birthdate': ticket.birthdate_on_ticket if ticket.birthdate_on_ticket else booker.birthdate,
                    'role': role,
                    'comment': ticket.comment_on_ticket if ticket.comment_on_ticket else "",
                    'guide_comment': ticket.guide_comment if ticket.guide_comment else "",
                    'guide': ticket.guide if ticket.guide else "",
                },
                'extra_questions': extra_questions

            })
    return bookings


@EVENTS.route('/event/participants/export')
def page_participants_export():
    """
    Export Participants
    """
    if not current_user.is_authenticated:
        return redirect(url_for('auth.login'))

    event_id = request.args.get('event_id')
    event = get_managed_event(event_id)
    participants = get_participants(event)['confirmed']
    io_output = io.StringIO()
    writer = csv.writer(io_output, delimiter=';' )

    extra_question_headers = [csv_safe(x.field_name) for x in event.custom_fields]

    writer.writerow([
      'Bucher',
      'Buchungs Datum',
      'Teilnehmer',
      'Telefon',
      'E-Mail',
      'Medien Optin',
      'Daten Optin',
      'Vereinsrolle',
      'Alter',
      'Kommentar',

    ]+ extra_question_headers)
    for line in participants:
        writer.writerow([csv_safe(value) for value in [
            line['ticket_info']['bucher'],
            line['booking_date'],
            line['ticket_owner'],
            line['ticket_info']['telefon'],
            line['ticket_info']['email'],
            line['ticket_info']['media_optin'],
            line['ticket_info']['data_optin'],
            line['ticket_info']['role'],
            age(line['ticket_info']['birthdate']),
            line['ticket_info']['comment'],
        ]+ [x[1] for x in line['extra_questions']]])

    return csv_attachment(io_output.getvalue(), event.event_name)


@EVENTS.route('/event/participants')
def page_participants():
    """
    Participants Page
    """
    event_id = request.args.get('event_id')

    if not current_user.is_authenticated:
        return redirect(url_for('auth.login'))

    event = Event.objects.get(id=event_id)
    if not current_user.may_see_participants(event):
        abort(403)

    context = {}


    # Der Sammel-Mailto ist Guides vorbehalten: er enthaelt auch Adressen von
    # Teilnehmern ohne Datenfreigabe
    emails = []
    participants = get_participants(event)
    if current_user.may_manage_event(event):
        for part in participants['confirmed']:
            email = part['ticket_info']['email']
            if email and email not in emails:
                emails.append(email)

    context['event'] = event
    context['emails'] = emails
    context['bookings'] = participants
    extra_tickets_grouped = {}
    
    # Collect all extra tickets from all states
    for state in ['confirmed', 'unconfirmed', 'waitinglist']:
        for ticket in participants[state]:
            if not ticket['is_extra_ticket']:
                continue
            ticket_info = ticket['ticket_info']
            extra_tickets_grouped.setdefault(ticket_info['name'], [])
            extra_tickets_grouped[ticket_info['name']].append((
                ticket['id'], ticket['ticket_owner'], ticket_info['comment'], 
                ticket_info['guide_comment'], ticket_info['birthdate'], 
                ticket['is_paid'], ticket_info['bucher'], ticket_info['bucher_user_id']
            ))
    
    context['extra_tickets'] = extra_tickets_grouped

    return render_template('event_participants.html', **context)
#.
#   . Billing

@EVENTS.route('/event/change_paidstatus', methods=['POST'])
@login_required
@with_event_lock
def change_paidstatus():
    """
    Helper to mark Tickets paid
    """
    job = request.form['job']
    ticket_id = request.form['ticket_id']
    event_id = request.form['event_id']

    event = get_managed_event(event_id)
    ticket = event.get_booked_ticket(ticket_id)
    if not ticket:
        return {'success': False, 'message': 'Ticket nicht gefunden'}, 404

    set_paid_status(ticket, job)
    event.save()

    return {}


def set_paid_status(ticket, job):
    """Zahlstand eines Tickets setzen: paid, unpaid, free, unfree, transfer, untransfer"""
    if job == 'paid':
        ticket.is_paid = True
        ticket.is_transfer = False  # Ueberweisung ist eingegangen
    elif job == 'unpaid':
        ticket.is_paid = False
    elif job == 'free':
        ticket.is_free = True
        ticket.is_paid = True  # frei gilt als erledigt, nicht mehr offen
    elif job == 'unfree':
        ticket.is_free = False
        ticket.is_paid = False
    elif job == 'transfer':
        ticket.is_transfer = True
    elif job == 'untransfer':
        ticket.is_transfer = False

@EVENTS.route('/event/bulk_paidstatus', methods=['POST'])
@login_required
@with_event_lock
def bulk_paidstatus():
    """
    Alle Tickets eines Events auf bezahlt/unbezahlt setzen
    """
    job = request.form['job']
    event_id = request.form['event_id']

    event = get_managed_event(event_id)
    new_state = job == 'all_paid'
    for parti in event.participations:
        for ticket in parti.tickets:
            ticket.is_paid = new_state
            if new_state:
                ticket.is_transfer = False
    event.save()

    return {}

@EVENTS.route('/event/bulk_change_price', methods=['POST'])
@login_required
@with_event_lock
def bulk_change_price():
    """
    Preis eines Ticket-Typs fuer alle Buchungen setzen
    """
    event_id = request.form.get('event_id')
    ticket_name = request.form.get('ticket_name')
    new_price = request.form.get('new_price')

    event = get_managed_event(event_id)

    try:
        new_price = parse_price(new_price)
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'Invalid price format'}), 400

    # Ticket-Definition anpassen, damit auch zukuenftige Buchungen den neuen Preis haben
    for ticket_def in event.tickets:
        if ticket_def.name == ticket_name:
            ticket_def.price = new_price

    updated = 0
    for parti in event.participations:
        for ticket in parti.tickets:
            if ticket.ticket_name == ticket_name:
                ticket.custom_price = new_price
                updated += 1
    event.save()

    return jsonify({'success': True, 'new_price': new_price, 'updated': updated})

@EVENTS.route('/event/change_price', methods=['POST'])
@login_required
@with_event_lock
def change_price():
    """
    Helper to change ticket prices for guides
    """
    event_id = request.form.get('event_id')
    ticket_id = request.form.get('ticket_id')
    new_price = request.form.get('new_price')
    
    event = get_managed_event(event_id)

    try:
        new_price = parse_price(new_price)
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': 'Invalid price format'}), 400

    # Find the ticket and update its custom price
    for parti in event.participations:
        for ticket in parti.tickets:
            if str(ticket.ticket_id) == str(ticket_id):
                ticket.custom_price = new_price
                event.save()
                return jsonify({'success': True, 'new_price': new_price})
    
    return jsonify({'success': False, 'message': 'Ticket not found'}), 404

@EVENTS.route('/event/extra_tickets/<category>')
def page_extra_tickets(category):
    """
    Extra Tickets Category Page for Guides
    """
    event_id = request.args.get('event_id')

    if not current_user.is_authenticated:
        return redirect(url_for('auth.login'))

    event = get_managed_event(event_id)
    context = {}

    participants = get_participants(event)
    
    # Filter for the specific category from all states
    category_tickets = []
    for state in ['confirmed', 'unconfirmed', 'waitinglist']:
        for ticket in participants[state]:
            if not ticket['is_extra_ticket']:
                continue
            ticket_info = ticket['ticket_info']
            if ticket_info['name'] == category:
                category_tickets.append((
                    ticket['id'], ticket['ticket_owner'], ticket_info['comment'], 
                    ticket_info['guide_comment'], ticket_info['guide'], ticket_info['birthdate'], 
                    ticket['is_paid'], ticket_info['bucher'], ticket_info['bucher_user_id']
                ))

    context['event'] = event
    context['category'] = category
    context['tickets'] = category_tickets

    return render_template('event_extra_tickets.html', **context)

@EVENTS.route('/event/extra_tickets_export/<category>')
def page_extra_tickets_export(category):
    """
    Export Extra Tickets for specific category
    """
    if not current_user.is_authenticated:
        return redirect(url_for('auth.login'))

    event_id = request.args.get('event_id')
    event = get_managed_event(event_id)
    
    participants = get_participants(event)
    
    # Filter for the specific category from all states
    category_tickets = []
    for state in ['confirmed', 'unconfirmed', 'waitinglist']:
        for ticket in participants[state]:
            if not ticket['is_extra_ticket']:
                continue
            ticket_info = ticket['ticket_info']
            if ticket_info['name'] == category:
                category_tickets.append({
                    'id': ticket['id'], 
                    'ticket_owner': ticket['ticket_owner'], 
                    'comment': ticket_info['comment'], 
                    'guide': ticket_info['guide'], 
                    'guide_comment': ticket_info['guide_comment'], 
                    'birthdate': ticket_info['birthdate'], 
                    'is_paid': ticket['is_paid'], 
                    'bucher': ticket_info['bucher'], 
                    'bucher_user_id': ticket_info['bucher_user_id'],
                    'booking_date': ticket['booking_date']
                })
    
    io_output = io.StringIO()
    writer = csv.writer(io_output, delimiter=';')

    writer.writerow([
        'Teilnehmer',
        'Teilnehmer Kommentar',
        'Guide Kommentar',
        'Guide',
        'Jahrgang',
        'Bezahlt'
    ])
    
    # Sort tickets by guide if guide is set, otherwise keep original order
    sorted_tickets = sorted(category_tickets, key=lambda x: x['guide'] or x['ticket_owner'] or '')
    
    for ticket in sorted_tickets:
        writer.writerow([csv_safe(value) for value in [
            ticket['ticket_owner'],
            ticket['comment'],
            ticket['guide_comment'],
            ticket['guide'],
            ticket['birthdate'].strftime('%m/%Y') if ticket['birthdate'] else '',
            'Ja' if ticket['is_paid'] else 'Nein'
        ]])

    return csv_attachment(io_output.getvalue(), f"{event.event_name}_{category}")

@EVENTS.route('/event/billing')
def page_billing():
    """
    Participants Page
    """
    event_id = request.args.get('event_id')

    if not current_user.is_authenticated:
        return redirect(url_for('auth.login'))

    event = get_managed_event(event_id)
    event.ensure_booking_refs()
    context = {}


    participants = get_participants(event)

    tickets = {
    }

    def sort_ticket(ticket):
        bucher = ticket['ticket_info']['bucher']
        tickets.setdefault(bucher, {'paid': [], 'unpaid': [], 'free': [], 'transfer': []})
        if ticket['is_free']:
            tickets[bucher]['free'].append(ticket)
        elif ticket['is_transfer']:
            tickets[bucher]['transfer'].append(ticket)
        elif ticket['is_paid']:
            tickets[bucher]['paid'].append(ticket)
        else:
            tickets[bucher]['unpaid'].append(ticket)

    for ticket in participants['confirmed']:
        sort_ticket(ticket)

    for ticket in participants['unconfirmed']:
        if not ticket['is_extra_ticket']:
            continue
        sort_ticket(ticket)

    total_billed = 0
    total_unbilled = 0
    total_transfer = 0
    for bucher in tickets:
        for ticket in tickets[bucher]['paid']:
            total_billed += ticket['price']
        for ticket in tickets[bucher]['unpaid']:
            total_unbilled += ticket['price']
        for ticket in tickets[bucher]['transfer']:
            total_transfer += ticket['price']

    for bucher in tickets.copy():
        total_pay = 0
        for ticket in tickets[bucher]['unpaid']:
            total_pay += ticket['price']
        # Bucher mit vorgemerkter Ueberweisung oder frei markierten Tickets sichtbar
        # lassen, auch wenn nichts offen ist (sonst kein Ruecknahme-Button)
        if total_pay == 0 and not tickets[bucher]['transfer'] and not tickets[bucher]['free']:
            del tickets[bucher]
        else:
            tickets[bucher]['total'] = total_pay



    context['event'] = event
    context['bookings'] = tickets
    context['total_billed'] = total_billed
    context['total_unbilled'] = total_unbilled
    context['total_transfer'] = total_transfer


    return render_template('event_billing.html', **context)

@EVENTS.route('/event/finance')
def page_finance():
    """
    Finanzuebersicht: potenzielle Einnahmen vs. Ausgaben
    """
    event_id = request.args.get('event_id')

    if not current_user.is_authenticated:
        return redirect(url_for('auth.login'))

    event = get_managed_event(event_id)
    participants = get_participants(event)

    received = 0
    outstanding = 0
    transfer = 0
    free_count = 0

    def account(ticket):
        nonlocal received, outstanding, transfer, free_count
        if ticket['is_free']:
            free_count += 1
        elif ticket['is_transfer']:
            transfer += ticket['price']
        elif ticket['is_paid']:
            received += ticket['price']
        else:
            outstanding += ticket['price']

    for ticket in participants['confirmed']:
        account(ticket)
    for ticket in participants['unconfirmed']:
        if ticket['is_extra_ticket']:
            account(ticket)

    potential = received + outstanding + transfer
    expenses = sum(c.price for c in event.costs if c.price)
    expenses_paid = sum(c.price for c in event.costs if c.price and c.is_paid)
    expenses_open = expenses - expenses_paid

    # Ausgaben pro Person aggregieren
    persons = {}
    for cost in event.costs:
        key = cost.person or ''
        person = persons.setdefault(key, {'total': 0, 'paid': 0, 'open': 0, 'count': 0})
        amount = cost.price or 0
        person['total'] += amount
        person['count'] += 1
        if cost.is_paid:
            person['paid'] += amount
        else:
            person['open'] += amount
    for person in persons.values():
        person['all_paid'] = person['open'] == 0

    context = {
        'event': event,
        'received': received,
        'outstanding': outstanding,
        'transfer': transfer,
        'potential': potential,
        'free_count': free_count,
        'costs': event.costs,
        'expenses': expenses,
        'expenses_paid': expenses_paid,
        'expenses_open': expenses_open,
        'persons': persons,
        'balance_current': received - expenses,
        'balance_potential': potential - expenses,
    }
    return render_template('event_finance.html', **context)

def cost_from_form(event):
    """
    Kostenposition zum Formularfeld index. Negative Indizes zaehlen in Python von
    hinten und wuerden sonst die falsche Position treffen.
    """
    try:
        index = int(request.form['index'])
    except ValueError:
        return None
    return event.costs[index] if 0 <= index < len(event.costs) else None

@EVENTS.route('/event/finance/add_cost', methods=['POST'])
@login_required
def add_cost():
    """
    Kostenposition zum Event hinzufuegen
    """
    event_id = request.form['event_id']
    event = get_managed_event(event_id)

    cost = EventCost()
    cost.name = request.form.get('name')
    cost.person = request.form.get('person')
    try:
        cost.price = parse_price(request.form.get('price') or 0)
    except ValueError:
        cost.price = 0
    cost.date = parse_form_date(request.form.get('date'))
    event.costs.append(cost)
    event.save()

    return redirect(url_for('EVENTS.page_finance', event_id=event_id))

@EVENTS.route('/event/finance/edit_cost', methods=['POST'])
@login_required
def edit_cost():
    """
    Kostenposition bearbeiten (inkl. Bezahlt-Status)
    """
    event_id = request.form['event_id']
    event = get_managed_event(event_id)

    cost = cost_from_form(event)
    if not cost:
        return redirect(url_for('EVENTS.page_finance', event_id=event_id))

    cost.name = request.form.get('name')
    cost.person = request.form.get('person')
    try:
        cost.price = parse_price(request.form.get('price') or 0)
    except ValueError:
        cost.price = 0
    cost.date = parse_form_date(request.form.get('date'))
    cost.is_paid = request.form.get('is_paid') == 'y'
    event.save()

    return redirect(url_for('EVENTS.page_finance', event_id=event_id))

@EVENTS.route('/event/finance/mark_person_paid', methods=['POST'])
@login_required
def mark_person_paid():
    """
    Alle Ausgaben einer Person als bezahlt/offen markieren
    """
    event_id = request.form['event_id']
    person = request.form.get('person', '')
    job = request.form['job']

    event = get_managed_event(event_id)
    new_state = job == 'paid'
    for cost in event.costs:
        if (cost.person or '') == person:
            cost.is_paid = new_state
    event.save()

    return redirect(url_for('EVENTS.page_finance', event_id=event_id))

@EVENTS.route('/event/finance/delete_cost', methods=['POST'])
@login_required
def delete_cost():
    """
    Kostenposition entfernen
    """
    event_id = request.form['event_id']
    event = get_managed_event(event_id)

    cost = cost_from_form(event)
    if cost:
        event.costs.remove(cost)
        event.save()

    return redirect(url_for('EVENTS.page_finance', event_id=event_id))

#.
#   . Event Details Page

# Buchungen angemeldeter Nutzer: Limit pro Konto statt pro IP, damit ein
# Vereinsheim-WLAN zur Buchungsoeffnung nicht ausgebremst wird
BOOKING_LIMIT = "5/minute;30/hour"


def booking_layout(event):
    """
    Was das Anmeldeformular einer Tour anbietet. Gibt es Haupt- und Zusatztickets,
    waehlt man die Zusatztickets direkt pro Person (= Haupt-Ticket) statt als
    Anzahl. Anzahl 0 heisst bei Zusatztickets: ohne Limit.
    """
    event_tickets = event.tickets
    main_tickets = [(idx, x) for idx, x in enumerate(event_tickets) if not x.is_extra_ticket]
    extra_tickets = [(idx, x) for idx, x in enumerate(event_tickets) if x.is_extra_ticket]
    extras_per_person = bool(main_tickets and extra_tickets)
    return SimpleNamespace(
        main_tickets=main_tickets,
        extra_tickets=extra_tickets,
        extras_per_person=extras_per_person,
        select_tickets=[x for x in event_tickets if not (extras_per_person and x.is_extra_ticket)],
        # Ein Block pro moeglicher Person (Ticket x Anzahl) fuer Name, Kontakt und
        # Zusatztickets. Haupt-Tickets zuerst: die erste gebuchte Person ist ohne
        # Angaben der Bucher selbst.
        person_slots=[{'idx': idx, 'ticket': x.name, 'slot': slot, 'is_extra': x.is_extra_ticket}
                      for idx, x in sorted(enumerate(event_tickets), key=lambda y: y[1].is_extra_ticket)
                      if not (extras_per_person and x.is_extra_ticket)
                      for slot in range(x.maximum_tickets or 0)],
    )


def registration_open(event, now):
    """Liegt now im Buchungszeitraum der Tour?"""
    if event.booking_until and event.booking_from:
        return event.booking_until >= now >= event.booking_from
    return True


def book_event(event, data, getlist):
    """
    Anmeldung des angemeldeten Kontos aus Formularfeldern (Web und App-API):
    ticket_<Name> (Anzahl), person_<idx>_<slot>_<name|email|phone|birthdate>,
    person_<idx>_<slot>_custom_<frage>, extra_<idx>_<slot> (Liste, ueber
    getlist), comment, media_optin_event und remember_persons. Gibt (Teilnahme, []) oder (None, Fehlertexte) zurueck.
    """
    now = datetime.now()
    event_id = str(event.id)
    layout = booking_layout(event)
    event_tickets, select_tickets = event.tickets, layout.select_tickets
    extra_tickets, extras_per_person = layout.extra_tickets, layout.extras_per_person
    person_slots, custom_fields = layout.person_slots, event.custom_fields
    errors = []

    if event.start_date and event.start_date < now:
        errors.append("Das Event hat bereits stattgefunden")

    if not registration_open(event, now):
        errors.append("Die Anmeldung auf das Event ist noch nicht freigeschaltet")

    if event.pending_approval:
        errors.append("Die Tour ist noch nicht freigegeben")

    owner_section = event.owner_section()
    if getattr(owner_section, 'cancellation_terms_text', None) \
            and not data.get('accept_cancellation_terms'):
        errors.append("Bitte akzeptiere die Stornobedingungen.")

    comment = data.get('comment') or ''
    if len(comment) > COMMENT_MAX:
        errors.append(f"Der Kommentar darf höchstens {COMMENT_MAX} Zeichen lang sein.")

    ticket_data = {ticket.name: {'name': ticket.name, 'desc': ticket.description,
                                 'is_extra': ticket.is_extra_ticket}
                   for ticket in event_tickets}
    wanted_seats = {}
    for ticket in select_tickets:
        try:
            wanted = int(data.get(f'ticket_{ticket.name}') or 0)
        except ValueError:
            wanted = -1
        if not 0 <= wanted <= (ticket.maximum_tickets or 0):
            errors.append(f"Ungültige Anzahl für {ticket.name}.")
            continue
        if wanted == 0:
            continue
        wanted_seats[ticket.name] = wanted

    # Zusatztickets pro Person: (Haupt-Ticket, Person, Zusatzticket)
    extra_wishes = []
    for slot in person_slots if extras_per_person else []:
        for extra_idx in getlist(f"extra_{slot['idx']}_{slot['slot']}"):
            extra = dict(extra_tickets).get(int(extra_idx)) if extra_idx.isdigit() else None
            if not extra:
                continue
            if slot['slot'] >= wanted_seats.get(slot['ticket'], 0):
                errors.append(f"{extra.name} ist für {slot['ticket']}, Person {slot['slot'] + 1} "
                              "gewählt, diese Person ist aber nicht gebucht.")
                continue
            extra_wishes.append((slot['ticket'], slot['slot'], extra.name))

    # Personendaten pro gebuchtem Platz, die erste Person ist ohne Angaben der Bucher
    persons_data = {}
    for slot in person_slots:
        if slot['slot'] >= wanted_seats.get(slot['ticket'], 0):
            continue
        person, error = booking_person(data, slot, first=not persons_data, questions=custom_fields)
        if error:
            errors.append(error)
        persons_data[(slot['ticket'], slot['slot'])] = person
    for _, extra in extra_tickets:
        num = sum(1 for wish in extra_wishes if wish[2] == extra.name)
        if extra.maximum_tickets and num > extra.maximum_tickets:
            errors.append(f"{extra.name} kann pro Anmeldung höchstens "
                          f"{extra.maximum_tickets} mal gebucht werden.")

    if not wanted_seats:
        errors.append("Du hast keine Tickets gewählt.")

    if errors:
        return None, errors

    new_participation = EventParticipation()
    new_participation.booking_date = now
    new_participation.booking_ref = new_booking_ref()
    if getattr(owner_section, 'cancellation_terms_text', None):
        new_participation.cancellation_terms_accepted = now

    try:
        # Platzvergabe pro Event serialisieren: Ohne Lock lesen viele
        # gleichzeitige Buchungen (Stichtag!) denselben Stand, alle sehen
        # freie Plaetze und das Event wird ueberbucht.
        with event_lock(event_id):
            event.reload()
            ticket_stats = event.get_ticket_stats()
            for wish in extra_wishes:
                wanted_seats[wish[2]] = wanted_seats.get(wish[2], 0) + 1
            # Die Hoechstzahl pro Anmeldung gilt fuer alle Buchungen des Kontos
            # zusammen, sonst fuellt eine Folge von Anmeldungen die Tour
            already = {}
            for ticket in event.get_tickets_of_user(current_user):
                already[ticket.ticket_name] = already.get(ticket.ticket_name, 0) + 1
            too_many = [ticket for ticket in event_tickets
                        if ticket.maximum_tickets and ticket.name in wanted_seats
                        and already.get(ticket.name, 0) + wanted_seats[ticket.name]
                            > ticket.maximum_tickets]
            if too_many:
                return None, [f"{ticket.name} kann pro Konto höchstens {ticket.maximum_tickets} "
                              f"mal gebucht werden, du hast schon {already.get(ticket.name, 0)}."
                              for ticket in too_many]
            # Personen belegen Plaetze der Tour, die Anmeldung bleibt zusammen:
            # passt sie nicht komplett, geht sie komplett auf die Warteliste
            free_places = event.free_places()
            persons = sum(num for name, num in wanted_seats.items()
                          if not ticket_data[name]['is_extra'])
            # Haupt-Tickets zuerst, die Zusatztickets haengen sich daran
            booked = {}
            for ticket_name, num in sorted(wanted_seats.items(),
                                           key=lambda x: ticket_data[x[0]]['is_extra']):
                places = ticket_stats['max'][ticket_name] - ticket_stats.get(ticket_name, 0)
                if free_places is not None and not ticket_data[ticket_name]['is_extra']:
                    waitinglist = persons > free_places
                else:
                    # Zusatztickets und Touren ohne Platzzahl: Kontingent des Tickets
                    unlimited = extras_per_person and ticket_data[ticket_name]['is_extra'] \
                        and not ticket_stats['max'][ticket_name]
                    waitinglist = places < num and not unlimited
                extra_mains = [booked[main][slot] for main, slot, extra in extra_wishes
                               if extra == ticket_name]
                for number in range(num):
                    ticket = OwnedTicket()
                    ticket.ticket_id = uuid.uuid4().hex
                    ticket.ticket_name = ticket_name
                    ticket.ticket_comment = ticket_data[ticket_name]['desc']
                    ticket.confirmed = False
                    person = persons_data.get((ticket_name, number)) \
                        or booking_person({}, None, first=True)[0]
                    for field, value in person.items():
                        setattr(ticket, field, value)
                    ticket.comment_on_ticket = comment
                    ticket.is_extra_ticket = ticket_data[ticket_name]['is_extra']
                    ticket.waitinglist = waitinglist
                    if number < len(extra_mains):
                        ticket.take_person_from(extra_mains[number])
                    booked.setdefault(ticket_name, []).append(ticket)
                    new_participation.tickets.append(ticket)

            new_participation.comment = comment
            new_participation.user = current_user
            # Geteilte Tour: die allgemeine Einwilligung galt der eigenen Sektion,
            # hier zaehlt nur die Antwort auf den Text der Sektion der Tour. In der
            # eigenen Sektion gilt ohne Haken die Einwilligung aus dem Profil.
            if data.get('media_optin_event'):
                new_participation.media_optin = True
                new_participation.media_optin_date = now
            elif event.shared_from():
                new_participation.media_optin = False
            # Warteliste richtet sich nach den Personen, nicht nach ihren Zusatztickets
            new_participation.waitinglist = any(
                x.waitinglist for x in new_participation.tickets
                if not (extras_per_person and x.is_extra_ticket))
            # all_objects: auch geteilte Touren der Partnersektionen (oben per visible geladen)
            Event.all_objects(id=event_id).update_one(push__participations=new_participation)
    except LockError:
        return None, ["Gerade buchen sehr viele gleichzeitig. Bitte versuche es in ein paar "
                      "Sekunden erneut."]

    current_user.add_event(event)
    if data.get('remember_persons'):
        current_user.remember_persons([x for x in new_participation.tickets if not x.is_extra_ticket])

    notify_new_booking(event, current_user, new_participation)
    return new_participation, []


@EVENTS.route('/event/details', methods=['GET', 'POST'])
@limiter.limit(LOGIN_LIMIT, methods=['POST'], exempt_when=lambda: current_user.is_authenticated)
@limiter.limit(BOOKING_LIMIT, methods=['POST'], key_func=lambda: f"user:{current_user.get_id()}",
               exempt_when=lambda: not current_user.is_authenticated)
def page_details():
    """
    Detail Page for Event
    """
    event_id = request.args.get('event_id')

    event = Event.visible().get(id=event_id)
    owner_section = event.owner_section()
    login_form = LoginForm(request.form)

    class EventRegForm(EventRegisterForm):
        """
        Event Reg Form
        """

    extra_categories = [(x.name.lower(), x.name) for x in owner_section.event_categories_full]
    categories = [(None, "Alle")] + extra_categories
    ticket_stats = event.get_ticket_stats()

    layout = booking_layout(event)
    main_tickets, extra_tickets = layout.main_tickets, layout.extra_tickets
    extras_per_person, select_tickets = layout.extras_per_person, layout.select_tickets
    person_slots = layout.person_slots
    for ticket in select_tickets:
        choices = [ (str(x), f'{x} mal') for x in range(ticket.maximum_tickets+1) ]
        places = ticket_stats['max'][ticket.name] - ticket_stats.get(ticket.name, 0)
        preisinfo = ""
        if ticket.price > 0:
            from application import format_euro  # pylint: disable=import-outside-toplevel
            preisinfo = f"(je Anmeldung: {format_euro(ticket.price)})"
        description = f": {ticket.description}" if ticket.description else ""
        setattr(EventRegForm, f"ticket_{ticket.name}",
            SelectField(Markup("<b>{}</b>{} {}").format(ticket.name, description, preisinfo),
                        choices=choices))


    register_form = EventRegForm(request.form)

    numbers = event.get_numbers()

    def format_ticket(lines):
        """ Format Helper for EmbeddedDocument
        """
        table = []
        for line in lines:
            table.append([
              ('Name', line.name),
              ('Beschreibung', line.description),
              ('Preis Euro', line.price),
              ('Max. pro Konto', line.maximum_tickets),
            ])
        return table

    detail_fields = [
      ("Kategorie", dict(categories).get(event.event_category), 'string'),
      ("Start", event.start_date.strftime("%d.%m.%Y %H:%M") if event.start_date else None, 'string'),
      # Im Admin-Panel angelegte Events haben nicht unbedingt ein Enddatum
      ("Ende", event.end_date.strftime("%d.%m.%Y %H:%M ") if event.end_date else None, 'string'),
      ('Tickets', format_ticket(event.tickets), 'table'),
    ]

    if getattr(event, 'hut', None):
        hut_label = event.hut.name
        if event.hut.region:
            hut_label = f"{event.hut.name} ({event.hut.region})"
        detail_fields.append(("Hütte", hut_label, 'string'))

    free_places = event.free_places()
    if free_places is not None:
        detail_fields += [
            # Als Text, sonst fiele die 0 ("ausgebucht") unten aus der Liste
            ("Freie Plätze insgesamt", str(free_places), 'string'),
        ]


    if event.min_places:
        detail_fields += [
            ('Mindestteilnehmerzahl', event.min_places, 'string'),
        ]

    detail_fields += [
      ("Anmeldungen bestätigt", numbers['confirmed'], 'string'),
      ("Anmeldungen unbestätigt", numbers['wait_for_confirm'], 'string'),
      ("Auf Warteliste", numbers['waitlist'], 'string'),
    ]
    if event.booking_from:
        detail_fields += [
          ("Buchbar ab" , event.booking_from.strftime("%d.%m.%Y %H:%M "), 'string'),
        ]
    if event.booking_until:
        detail_fields += [
          ("Buchbar bis" , event.booking_until.strftime("%d.%m.%Y %H:%M "), 'string'),
        ]

    if event.event_type != 'notour':
        detail_fields += [
          ("Schwierigkeit", difficult_to_icon(event.difficulty, 1), 'string'),
          ("Kondition", difficult_to_icon(event.shape, 2), 'string'),
          ('Länge in km', event.length_km, 'string'),
          ('Höhenmeter', event.altitude_difference, 'string'),
          ('Dauer in Stunden', event.length_h, 'string'),
        ]

    event_details = {}
    for title, data, mode in detail_fields:
        if data:
            event_details[title] = (data, mode)


    event_details_list = []
    higest_level = 'attendant'
    for guide in event.event_owners:
        # Altbestand: Verweis auf einen inzwischen geloeschten User
        if not isinstance(guide, User):
            continue
        guide_role = guide.role_in(owner_section)
        if guide_role == 'guide':
            higest_level = 'guide'
        elif higest_level != 'guide' and guide_role == 'youthguide':
            higest_level = 'youthguide'
        event_details_list.append(
            # Global Admins haben oft keine Vereinsrolle
            (f'Verantwortlicher {roles_dict.get(guide_role, "")}'.strip(), f"{guide.first_name} {guide.last_name}, {guide.email}", "string")
        )


    event_details_list += [(x, y[0], y[1]) for x, y in event_details.items()]

    overview = details_overview(event, numbers, free_places, higest_level)

    now = datetime.now()
    registration_enabled = registration_open(event, now)

    context = {
        'event' : event,
        'shared_from': event.shared_from(),
        'consent_text': owner_section.media_consent_text if owner_section is not None else None,
        'cancellation_terms': getattr(owner_section, 'cancellation_terms_text', None),
        'may_approve': event.pending_approval and current_user.is_authenticated
                       and current_user.is_admin() and current_user.may_manage_event(event),
        'higest_guide_level' : higest_level,
        'registration_enabled': registration_enabled,
        'questions': event.custom_fields,
        'custom_max': CUSTOM_FIELD_MAX,
        'saved_persons': [{'name': x.name, 'email': x.email or '', 'phone': x.phone or '',
                           'birthdate': x.birthdate.isoformat() if x.birthdate else ''}
                          for x in current_user.saved_persons]
                         if current_user.is_authenticated else [],
        'event_ticket_ids': [x.name for x in select_tickets],
        'main_tickets': main_tickets,
        'extra_tickets': extra_tickets,
        'person_slots': person_slots,
        'extras_per_person': extras_per_person,
        'name_max': TICKET_NAME_MAX,
        'phone_max': PHONE_MAX,
        'email_max': EMAIL_MAX,
        'event_id': event_id,
        'event_details' : event_details_list,
        'overview': overview,
        'LoginForm': login_form,
        'regform': register_form,
    }

    if current_user.is_authenticated and register_form.validate_on_submit():
        participation, errors = book_event(event, request.form, request.form.getlist)
        for error in errors:
            flash(error, 'danger')
        if participation:
            return redirect(url_for('EVENTS.page_mybooking', event_id=str(event.id)))

    if not current_user.is_authenticated:
        if login_form.validate_on_submit():
            next_url = url_for('EVENTS.page_details', event_id=str(event.id))
            if do_login(login_form, context, next_url) == TFA_PENDING:
                return redirect(url_for('auth.login_2fa'))

    if register_form.errors:
        flash(f"Bitte behebe die angezeigten Fehler in den Feldern {register_form.errors}", 'danger')

    return render_template('event_details.html', **context)
#.
#   . Event Create Page
@EVENTS.route('/create', methods=['GET', 'POST'])
@login_required
def page_create():
    """
    Create New Event Page
    """
    if not current_user.has_right('guide'):
        abort(403)

    event_id = request.args.get('event_id')
    event = None
    extra_categories = [(x.name.lower(), x.name) for x in current_section().event_categories_full]
    categories = [(None, "Keine")] + extra_categories

    if event_id and not request.form:
        # Make it possible to clone a event
        # This populates the form which can be saved as new
        event = Event.objects.get(id=event_id)
        event = event_populate(event)

        form = EventForm(obj=event)
        form.event_category.choices = categories
        form.hut.choices = hut_choices()
        form.hut.data = str(event.hut.id) if event.hut else ""
        form = populate_event_form(form, event)
    else:
        form = EventForm(request.form)
        form.event_category.choices = categories
        form.hut.choices = hut_choices()

    if form.validate_on_submit():
        new_event = Event()
        save_event_form(new_event, form)
        flash("Event wurde erzeugt", 'info')
        return redirect(url_for('EVENTS.page_details', event_id=str(new_event.id)))

    if form.errors:
        flash(f"Bitte behebe die angezeigten Fehler in den Feldern({form.errors})", 'danger')

    context = {
        'form': form,
        'huts': hut_rooms_map(),
        'show_members_only': has_partner_sections(),
        'selected_rooms': request.form.getlist('hut_rooms') if request.form
                          else list(getattr(event, 'hut_rooms', None) or []),
    }
    # Beim Klonen bleiben die Verantwortlichen der Vorlage vorausgewaehlt
    context.update(owner_context(event))

    return render_template('event_form.html', **context)
#.
