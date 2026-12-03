"""
Zahlungserinnerung: Touren mit payment_reminder_days schicken so viele Tage
vor Beginn jedem Bucher mit offenem Betrag einmal eine Mail. Laeuft taeglich
per Cron: flask --app app payment_reminders
"""
from datetime import datetime, timedelta

from flask import current_app, g
from redis.exceptions import LockError

from application import app
from application.events.models import Event, event_lock
from application.events.views import event_guides
from application.modules.email import send_email


def open_tickets(event, participation):
    """Bestaetigte Tickets mit Preis, die weder bezahlt, frei noch als Ueberweisung vorgemerkt sind"""
    result = []
    for ticket in participation.tickets:
        if not ticket.confirmed or ticket.waitinglist or ticket.is_paid or ticket.is_free \
                or ticket.is_transfer:
            continue
        price = event.ticket_price(ticket)
        if price > 0:
            result.append((ticket, price))
    return result


def booker_address(participation):
    """(E-Mail, Vorname) des Buchers, auch bei geloeschtem Konto aus dem Snapshot"""
    account = participation.account
    if account is not None:
        return account.email, account.first_name
    return participation.booker_email, (participation.booker_name or '').split(' ')[0]


def section_base_url(section):
    """Adresse der Sektion fuer die Links in der Mail"""
    if section is None:
        return None
    if section.hostnames:
        return f"https://{section.hostnames[0]}"
    base = current_app.config.get('SECTION_BASE_DOMAIN')
    return f"https://{section.slug}.{base}" if base else None


def due_events(now):
    """Touren, deren Erinnerungstag erreicht ist und die noch nicht begonnen haben"""
    for event in Event.all_objects(payment_reminder_days__gte=1, start_date__gt=now,
                                   pending_approval__ne=True):
        if event.start_date - timedelta(days=event.payment_reminder_days) <= now:
            yield event


def remind_event(event, now):
    """Mails fuer eine Tour verschicken, gibt die Zahl der Mails zurueck"""
    event.ensure_booking_refs()
    sent = 0
    with event_lock(event.id):
        event.reload()
        for participation in event.participations:
            if participation.payment_reminder_sent:
                continue
            tickets = open_tickets(event, participation)
            email, name = booker_address(participation)
            if not tickets or not email or '@' not in email:
                continue
            send_email(email, f"Zahlungserinnerung: {event.event_name}", 'email/payment_reminder',
                       greeting_name=name, event=event, participation=participation,
                       open_tickets=tickets, total=sum(price for _, price in tickets),
                       guides=event_guides(event))
            # Je Teilnahme atomar, damit nichts anderes an der Tour ueberschrieben wird
            Event.all_objects(id=event.id, participations__booking_ref=participation.booking_ref) \
                .update_one(set__participations__S__payment_reminder_sent=now)
            sent += 1
    return sent


def send_payment_reminders(now=None):
    """Alle faelligen Erinnerungen, je Tour im Request-Kontext ihrer Sektion"""
    now = now or datetime.now()
    total = 0
    for event in due_events(now):
        section = event.section
        if section is not None and not section.is_active(now):
            continue
        base_url = section_base_url(section)
        if base_url is None and section is not None:
            current_app.logger.warning("Sektion %s ohne Adresse, keine Erinnerung", section.slug)
            continue
        with app.test_request_context('/', base_url=base_url or 'http://localhost'):
            if section is not None:
                g.section = section
            try:
                total += remind_event(event, now)
            except LockError:
                current_app.logger.warning("Tour %s gesperrt, Erinnerung beim naechsten Lauf", event.id)
    return total


@app.cli.command('payment_reminders')
def payment_reminders():
    """Zahlungserinnerungen verschicken (taeglich per Cron)"""
    print(f"{send_payment_reminders()} Zahlungserinnerungen verschickt")
