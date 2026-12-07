from flask_wtf import FlaskForm
from wtforms import StringField, PasswordField, RadioField, SubmitField, BooleanField, \
                    TextAreaField, DateField, DateTimeLocalField, SelectField, FieldList, FormField, \
                    IntegerField, FloatField
from wtforms.widgets import TextArea
from wtforms.validators import InputRequired, Email, EqualTo, ValidationError, Optional, Length, NumberRange
from flask import current_app
from application.events.models import difficulties, Ticket, CustomField, event_types
from application import app
from application.models.config import Config




# Format von <input type="datetime-local">
DATETIME_LOCAL = '%Y-%m-%dT%H:%M'


class EventSearchForm(FlaskForm):
    """
    Formular to filter on event list page
    """
    filter_name = StringField("Name", validators=[])
    filter_category = SelectField("Kategorie")
    filter_date = DateField("Datum", validators=[Optional()])
    filter_own = BooleanField("Ich bin angemeldet")
    filter_future = BooleanField("Zukünftige", default="y")
    export = BooleanField("Export", default=False)
    filter_send = SubmitField("Filter")


class EventCustomField(FlaskForm):
    """
    Simple extra question field
    """
    class Meta:
        csrf = False

    field_name = StringField("Extra Frage", validators=[Optional()])

class TicketForm(FlaskForm):
    """
    Ticket Formular Field
    """
    class Meta:
        csrf = False

    name = StringField("Name", default="Teilnahme", validators=[Optional()])
    description = StringField("Beschreibung", validators=[Optional()])
    price = FloatField("Preis", validators=[Optional()])
    maximum_tickets = IntegerField("Max. pro Konto", validators=[Optional()])
    is_extra_ticket = BooleanField("Zusatzticket (belegt keinen Platz)", validators=[Optional()])


class EventForm(FlaskForm):
    """
    Event Formular
    """
    event_name = StringField("Touren Name", validators=[InputRequired()])
    event_teaser = StringField("Event Teaser", validators=[InputRequired()])
    event_category = SelectField("Kategorie", validators=[InputRequired()])
    hut = SelectField("Hütte (Übernachtung)", validators=[Optional()])
    event_type = SelectField("Touren Typ", choices=event_types, validators=[InputRequired()])
    event_description = TextAreaField("Beschreibung")
    places = IntegerField("Plätze auf Tour", default=7, validators=[Optional()])
    min_places = IntegerField("Mindestteilnehmerzahl", default=0, validators=[])
    start_date = DateTimeLocalField("Beginn", format=DATETIME_LOCAL, validators=[InputRequired()])
    end_date = DateTimeLocalField("Ende (leer = wie Beginn)", format=DATETIME_LOCAL, validators=[Optional()])
    booking_from = DateTimeLocalField("Buchbar ab (leer = sofort)", format=DATETIME_LOCAL, validators=[Optional()])
    booking_until = DateTimeLocalField("Buchbar bis (leer = bis Beginn)", format=DATETIME_LOCAL,
                                       validators=[Optional()])
    difficulty = RadioField("Schwierigkeit", choices=difficulties, default='keine',
                            validators=[InputRequired()])
    shape = RadioField("Kondition", choices=difficulties, default='keine', validators=[InputRequired()])
    # Leer = nicht angegeben, erscheint dann nicht auf der Tourseite
    length_h = IntegerField("Länge in Stunden", validators=[Optional()])
    length_km = IntegerField("Strecke in km", validators=[Optional()])
    altitude_difference = IntegerField("Höhenmeter", validators=[Optional()])
    custom_fields = FieldList(FormField(EventCustomField), min_entries=1)
    tickets = FieldList(FormField(TicketForm), min_entries=2)
    payment_reminder_days = IntegerField(
        "Zahlungserinnerung Tage vor Beginn (leer = keine)",
        validators=[Optional(), NumberRange(min=1, max=365, message="Bitte 1 bis 365 Tage")],
        render_kw={'min': 1, 'max': 365, 'inputmode': 'numeric'})
    members_only = BooleanField("Nur für Mitglieder dieser Sektion (nicht mit Partnersektionen teilen)")
    add_guide = BooleanField("Mich beim speichern als verantwortlichen eintragen")

    submit = SubmitField("speichern")

    def validate_tickets(self, field):
        """
        Nur optionale Tickets gehen nicht: sie belegen keine Plaetze, die
        Anmeldungen fehlen dann in allen Zahlen der Tour.
        """
        # tickets-0 ist die versteckte Vorlage
        tickets = [x.form for x in field.entries if x.name != 'tickets-0' and x.form.name.data]
        if tickets and all(x.is_extra_ticket.data for x in tickets):
            raise ValidationError("Mindestens ein Ticket darf kein Zusatzticket sein.")


# Freitext der Teilnehmer liegt in jedem gebuchten Ticket im Event-Dokument,
# das MongoDB auf 16 MB begrenzt. Grenzen grosszuegig, kein echter Wert stoesst an.
COMMENT_MAX = 1000
CUSTOM_FIELD_MAX = 500
TICKET_NAME_MAX = 100
PHONE_MAX = 50
EMAIL_MAX = 254  # RFC 5321
CLUB_ID_MAX = 50


def max_length(limit):
    """
    Laengenpruefung mit deutscher Fehlermeldung
    """
    return Length(max=limit, message=f"Höchstens {limit} Zeichen erlaubt")


class EventRegisterForm(FlaskForm):
    """
    Event Register Formular
    """
    class Meta:
        csrf = False
    comment = TextAreaField("Kommentar", validators=[Optional(), max_length(COMMENT_MAX)],
                            render_kw={'maxlength': COMMENT_MAX,
                                       'aria-describedby': 'comment_hint'})
    #custom_fields = FieldList(FormField(EventCustomField), min_entries=1)
    #tickets = FieldList(FormField(TicketForm), min_entries=1)
    submit = SubmitField("Anmelden")
