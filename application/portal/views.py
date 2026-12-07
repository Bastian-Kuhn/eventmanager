"""
Portal (PORTAL_HOSTNAME): Sektionen registrieren sich selbst, legen ihren
Admin an und verwalten Einstellungen und Abrechnung. Alles unter /portal,
damit es sich nicht mit den Routen der Sektionen ueberschneidet.
"""
import io
from datetime import datetime, timedelta

from bson import ObjectId
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from mongoengine.errors import NotUniqueError
from PIL import Image

from application import csrf, limiter, section_logo
from application.models.config import Category
from application.models.section import NOTIFY_FIELDS, Section, ref_id
from application.models.user import Membership, User
from application.modules import billing as stripe_billing
from application.modules import section_delete, section_transfer
from application.modules.email import has_own_mail, send_email, send_test_mail
from application.auth.views import mail_allowed
from application.portal.forms import RegisterForm, RegisterLoggedInForm, SettingsForm
from application.portal.terms import label_forms, terms
from application.user.views import CONFIRM_TOKEN_SECONDS

PORTAL = Blueprint('PORTAL', __name__, url_prefix='/portal')

# Leere Zeilen fuer neue Kategorien unter den vorhandenen
EMPTY_CATEGORY_ROWS = 3
LOGO_MAX_BYTES = 2 * 1024 * 1024


ALL_SECTIONS_LIMIT = 50


def _admin_sections(user):
    """Sektionen, in denen das Konto selbst Admin ist (globale Admins sehen die anderen extra)"""
    ids = [entry.section.pk for entry in user.memberships if entry.admin]
    return list(Section.objects(pk__in=ids).order_by('name'))


def _managed_section(slug):
    """Sektion laden, die der angemeldete User verwalten darf, sonst 404"""
    section = Section.objects(slug=slug).first()
    if section is None:
        abort(404)
    entry = current_user.membership(section)
    if not (current_user.is_global_admin() or (entry and entry.admin)):
        abort(404)
    return section


def section_address(section):
    host = (section.hostnames or [''])[0]
    return f"https://{host}/" if host else ''


@PORTAL.route('/')
def index():
    """Start: was das Portal ist, und die eigenen Sektionen"""
    sections = _admin_sections(current_user) if current_user.is_authenticated else []
    requests = [(section, other) for section in sections for other in partner_requests(section)]
    is_global = current_user.is_authenticated and current_user.is_global_admin()
    # Globale Admins: alle Sektionen mit Suche, bei vielen Vereinen nur die ersten
    query = (request.args.get('q') or '').strip()[:100] if is_global else ''
    all_sections, more = [], False
    if is_global:
        found = Section.objects(name__icontains=query) if query else Section.objects
        all_sections = list(found.order_by('name').limit(ALL_SECTIONS_LIMIT + 1))
        more = len(all_sections) > ALL_SECTIONS_LIMIT
        all_sections = all_sections[:ALL_SECTIONS_LIMIT]
    return render_template('portal_index.html', sections=sections, address=section_address,
                           requests=requests, pending=pending_admins() if is_global else [],
                           all_sections=all_sections, more=more, query=query, is_global=is_global,
                           total=Section.objects.count() if is_global else 0,
                           trial_days=current_app.config['TRIAL_DAYS'])


def pending_admins():
    """(Admin, Sektionen) fuer Admins, die ihre Mail-Adresse noch nicht bestaetigt haben"""
    pending = []
    for user in User.objects(email_unconfirmed=True, memberships__admin=True).order_by('-date_added'):
        ids = [entry._data.get('section') for entry in user.memberships if entry.admin]  # pylint: disable=protected-access
        sections = list(Section.objects(pk__in=[ref_id(x) for x in ids]).order_by('name'))
        if sections:
            pending.append((user, sections))
    return pending


@PORTAL.route('/freigabe', methods=['POST'])
@login_required
def approve_admin():
    """Globaler Admin bestaetigt die Mail-Adresse eines Sektionsadmins, wenn die Mail nicht ankam"""
    if not current_user.is_global_admin():
        abort(404)
    user_id = request.form.get('user_id') or ''
    user = User.objects(id=user_id, email_unconfirmed=True).first() if ObjectId.is_valid(user_id) else None
    if user is None:
        abort(404)
    user.email_unconfirmed = False
    user.save()
    current_app.logger.warning("Mail-Adresse %s von %s freigegeben", user.email, current_user.email)
    flash(f"{user.email} ist freigegeben und kann sich jetzt anmelden.", 'success')
    return redirect(url_for('PORTAL.index'))


def partner_requests(section):
    """Sektionen, die mit section teilen wollen, die section selbst noch nicht eingetragen hat"""
    own = [ref_id(ref) for ref in section._data.get('partner_sections') or []]  # pylint: disable=protected-access
    return list(Section.objects(partner_sections=section.pk, pk__nin=own).order_by('name'))


PARTNER_SEARCH_LIMIT = 20


def _partner_ids(section):
    return {ref_id(ref) for ref in section._data.get('partner_sections') or []}  # pylint: disable=protected-access


@PORTAL.route('/sektion/<slug>/partner')
@login_required
def partners(slug):
    """Touren teilen: Partner, Anfragen in beide Richtungen und Suche nach weiteren"""
    section = _managed_section(slug)
    own = _partner_ids(section)
    incoming = {str(other.pk): other for other in Section.objects(partner_sections=section.pk)}
    chosen = list(Section.objects(pk__in=list(own)).order_by('name'))
    query = (request.args.get('q') or '').strip()[:100]
    results = []
    if len(query) >= 2:
        results = list(Section.objects(name__icontains=query, pk__ne=section.pk)
                       .order_by('name').limit(PARTNER_SEARCH_LIMIT + 1))
    return render_template(
        'portal_partners.html', section=section, query=query,
        active=[other for other in chosen if str(other.pk) in incoming],
        outgoing=[other for other in chosen if str(other.pk) not in incoming],
        requests=[other for key, other in sorted(incoming.items(), key=lambda x: x[1].name)
                  if key not in own],
        results=results[:PARTNER_SEARCH_LIMIT], more=len(results) > PARTNER_SEARCH_LIMIT,
        own=own, incoming=incoming)


@PORTAL.route('/sektion/<slug>/partner', methods=['POST'])
@login_required
def partner_change(slug):
    """Partner eintragen (Anfrage oder Bestaetigung) oder austragen"""
    section = _managed_section(slug)
    partner_id = request.form.get('partner_id') or ''
    other = Section.objects(pk=partner_id, pk__ne=section.pk).first() if ObjectId.is_valid(partner_id) else None
    if other is None:
        abort(404)
    agreed = ref_id(section.pk) in _partner_ids(other)
    if request.form.get('action') == 'remove':
        Section.objects(pk=section.pk).update_one(pull__partner_sections=other.pk)
        flash(f"Ihr teilt eure Touren nicht mehr mit {other.name}." if agreed
              else f"Anfrage an {other.name} zurückgezogen.", 'success')
    else:
        Section.objects(pk=section.pk).update_one(add_to_set__partner_sections=other.pk)
        flash(f"{section.name} und {other.name} teilen ab jetzt ihre Touren." if agreed
              else f"Anfrage an {other.name} gestellt. Geteilt wird, sobald {other.name} zustimmt.", 'success')
    return redirect(url_for('PORTAL.partners', slug=section.slug))


def _new_host(slug):
    base = current_app.config.get('SECTION_BASE_DOMAIN')
    return f"{slug}.{base}" if base else ''


def _slug_taken(form):
    host = _new_host(form.slug.data)
    if Section.objects(slug=form.slug.data).first() or (host and Section.objects(hostnames=host).first()):
        form.slug.errors.append("Dieser Kurzname ist schon vergeben")
        return True
    return False


def _create_section(form, admin):
    host = _new_host(form.slug.data)
    section = Section(slug=form.slug.data, name=form.section_name.data.strip(),
                      hostnames=[host] if host else [], member_count=form.member_count.data,
                      nav_background_color='#5aaa28',
                      trial_until=datetime.now() + timedelta(days=current_app.config['TRIAL_DAYS']))
    try:
        section.save()
    except NotUniqueError:
        form.slug.errors.append("Dieser Kurzname ist schon vergeben")
        return None
    # Admin und Trainer: ohne Trainerrolle kaeme er nicht in die Tourverwaltung
    User.objects(id=admin.id).update_one(
        push__memberships=Membership(section=section, role='guide', admin=True))
    _notify_global_admins(section, admin)
    return section


def _notify_global_admins(section, admin):
    """Mail an die globalen Admins ueber die neue Sektion, Fehler verhindern die Anlage nicht"""
    try:
        kind = terms()['one']
        link = url_for('PORTAL.settings', slug=section.slug, _external=True)
        for user in User.objects(global_admin=True, email__ne=admin.email):
            send_email(user.email, f"Neue Registrierung: {section.name}", 'email/new_section',
                       new_section=section, admin=admin, kind=kind, link=link)
    except Exception:  # pylint: disable=broad-except
        current_app.logger.exception("Mail zur neuen Sektion fehlgeschlagen")


@PORTAL.route('/registrieren', methods=['GET', 'POST'])
@limiter.limit("10/hour", methods=['POST'])
def register():
    """Neue Sektion mit Testphase anlegen"""
    logged_in = current_user.is_authenticated
    form = label_forms(RegisterLoggedInForm() if logged_in else RegisterForm(), terms())
    if form.validate_on_submit() and not _slug_taken(form):
        if logged_in:
            admin = current_user
        else:
            email = form.email.data.lower()
            if User.objects(email=email).first():
                form.email.errors.append("Für diese Adresse gibt es schon ein Konto. "
                                         "Bitte melde dich zuerst an.")
                return render_template('portal_register.html', form=form, logged_in=logged_in), 200
            admin = User(email=email, first_name=form.first_name.data, last_name=form.last_name.data,
                         date_added=datetime.now(), email_unconfirmed=True)
            admin.set_password(form.password.data)
            try:
                admin.save()
            except NotUniqueError:
                form.email.errors.append("Für diese Adresse gibt es schon ein Konto.")
                return render_template('portal_register.html', form=form, logged_in=logged_in), 200
        section = _create_section(form, admin)
        if section is None:
            return render_template('portal_register.html', form=form, logged_in=logged_in), 200
        if logged_in:
            flash(f"{terms()['The']} {section.name} ist angelegt. Testphase bis "
                  f"{section.trial_until:%d.%m.%Y}.", 'success')
            return redirect(url_for('PORTAL.settings', slug=section.slug))
        if mail_allowed(admin.email):
            send_email(admin.email, "E-Mail-Adresse bestätigen", 'email/confirm_email',
                       user=admin, token=admin.generate_token(CONFIRM_TOKEN_SECONDS))
        flash(f"{terms()['The']} {section.name} ist angelegt. Wir haben dir einen Link zur "
              "Bestätigung deiner E-Mail-Adresse geschickt, danach kannst du dich hier anmelden.",
              'success')
        return redirect(url_for('PORTAL.index'))
    return render_template('portal_register.html', form=form, logged_in=logged_in)


def _own_mail_complete(form, section):
    """Mit eigenem Mailserver: Server noetig, zu einem Benutzer auch das Passwort"""
    if not form.own_mail.data:
        return True
    ok = True
    if not (form.mail_server.data or '').strip():
        form.mail_server.errors.append("Für den eigenen Mailserver bitte ausfüllen")
        ok = False
    if (form.mail_username.data or '').strip() and not (form.mail_password.data or section.mail_password):
        form.mail_password.errors.append("Zum Benutzer bitte das Passwort eintragen")
        ok = False
    return ok


def _logo_bytes(upload):
    """Hochgeladenes Logo pruefen, verkleinert als PNG zurueck, sonst None"""
    data = upload.read(LOGO_MAX_BYTES + 1)
    if len(data) > LOGO_MAX_BYTES:
        return None
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception:  # pylint: disable=broad-except
        return None
    image.thumbnail((600, 240))
    out = io.BytesIO()
    image.save(out, 'PNG')
    out.seek(0)
    return out


def _settings_page(form, section, mail_test=None):
    return render_template('portal_settings.html', form=form, section=section,
                           address=section_address(section), logo=section_logo(section),
                           mail_test=mail_test)


def _settings_form(section, fresh):
    """Formular der Einstellungen, frisch aus der Sektion befuellt oder aus dem POST"""
    form = label_forms(SettingsForm(obj=section, **({'formdata': None} if fresh else {})), terms())
    if fresh:
        form.own_mail.data = has_own_mail(section)
        for category in section.event_categories_full:
            form.categories.append_entry({'name': category.name, 'color': category.color})
        for _ in range(EMPTY_CATEGORY_ROWS):
            form.categories.append_entry({'name': '', 'color': '#5aaa28'})
    return form


@PORTAL.route('/sektion/<slug>', methods=['GET', 'POST'])
@login_required
def settings(slug):
    """Einstellungen einer Sektion"""
    section = _managed_section(slug)
    form = _settings_form(section, fresh=request.method == 'GET')
    if form.validate_on_submit() and _own_mail_complete(form, section):
        if form.logo.data:
            logo = _logo_bytes(form.logo.data)
            if logo is None:
                form.logo.errors.append("Das Bild ließ sich nicht lesen oder ist größer als 2 MB")
                return _settings_page(form, section)
            section.logo_image.replace(logo, content_type='image/png', filename='logo.png')
        old_members = section.member_count
        for field in ('name', 'member_count', 'nav_background_color', 'homepage_link',
                      'media_consent_text', 'cancellation_terms_text'):
            setattr(section, field, getattr(form, field).data or None)
        section.guide_mail_cc = (form.guide_mail_cc.data or '').strip() or None
        if form.own_mail.data:
            for field in ('mail_server', 'mail_username', 'mail_sender'):
                setattr(section, field, (getattr(form, field).data or '').strip() or None)
            section.mail_use_tls = bool(form.mail_use_tls.data)
            if form.mail_password.data:
                section.mail_password = form.mail_password.data
        else:
            # Versand ueber die Plattform: alte Zugangsdaten nicht liegen lassen
            section.mail_server = section.mail_username = section.mail_password = None
            section.mail_sender = None
            section.mail_use_tls = False
        section.require_approval = bool(form.require_approval.data)
        section.require_event_approval = bool(form.require_event_approval.data)
        for field in NOTIFY_FIELDS:
            setattr(section, field, bool(getattr(form, field).data))
        section.event_categories_full = [
            Category(name=entry.form.name.data.strip(), color=entry.form.color.data or '#5aaa28')
            for entry in form.categories if (entry.form.name.data or '').strip()]
        section.save()
        if section.member_count != old_members:
            try:
                stripe_billing.sync_quantity(section)
            except Exception:  # pylint: disable=broad-except
                current_app.logger.exception("Stripe-Menge fuer %s nicht angepasst", section.slug)
                flash("Gespeichert, aber die Menge im Abo ließ sich nicht anpassen. "
                      "Bitte melde dich bei uns.", 'warning')
                return redirect(url_for('PORTAL.settings', slug=section.slug))
        flash("Einstellungen gespeichert", 'success')
        return redirect(url_for('PORTAL.settings', slug=section.slug))
    return _settings_page(form, section)


@PORTAL.route('/sektion/<slug>/testmail', methods=['POST'])
@login_required
@limiter.limit("10/hour", methods=['POST'])
def test_mail(slug):
    """Testmail an die eigene Adresse mit den gespeicherten Einstellungen, Protokoll auf der Seite"""
    section = _managed_section(slug)
    ok, log = send_test_mail(section, current_user.email)
    current_app.logger.info("Testmail %s an %s: %s", section.slug, current_user.email,
                            'angenommen' if ok else log[-1])
    return _settings_page(_settings_form(section, fresh=True), section,
                          mail_test={'ok': ok, 'log': log, 'to': current_user.email})


@PORTAL.route('/sektion/<slug>/loeschen', methods=['GET', 'POST'])
@login_required
def delete(slug):
    """Sektion mit allen Daten loeschen (Admins der Sektion), mit Kurzname als Bestaetigung"""
    section = _managed_section(slug)
    if section.is_paid and not section.cancel_at_period_end:
        # Der Webhook kann fehlen, etwa bei einem Abo aus dem Stripe-Testmodus
        stripe_billing.refresh_subscription(section)
        section.reload()
    blocked = section_delete.blocked_reason(section)
    if request.method == 'POST' and not blocked:
        if (request.form.get('confirm') or '').strip() != section.slug:
            flash("Der Kurzname stimmt nicht, nichts wurde gelöscht.", 'danger')
        else:
            name = section.name
            counts = section_delete.delete_section(section)
            current_app.logger.warning("Sektion %s (%s) geloescht von %s: %s",
                                       slug, name, current_user.email, counts)
            flash(f"{name} ist gelöscht, mit {counts['events']} Touren, {counts['huts']} Hütten "
                  f"und {counts['users_deleted']} Konten.", 'success')
            return redirect(url_for('PORTAL.index'))
    return render_template('portal_delete.html', section=section, blocked=blocked,
                           counts=section_delete.contents(section))


@PORTAL.route('/sektion/<slug>/export', methods=['POST'])
@login_required
def export(slug):
    """Alle Daten der Sektion als Datei, fuer den Umzug in eine andere Installation"""
    section = _managed_section(slug)
    data, counts = section_transfer.export_section(section)
    current_app.logger.warning("Sektion %s exportiert von %s: %s", slug, current_user.email, counts)
    return send_file(io.BytesIO(data), mimetype='application/gzip', as_attachment=True,
                     download_name=f"{slug}-{datetime.now():%Y-%m-%d}.json.gz")


@PORTAL.route('/sektion/<slug>/abrechnung')
@login_required
def billing(slug):
    """Stand der Abrechnung"""
    section = _managed_section(slug)
    return render_template('portal_billing.html', section=section,
                           billing_enabled=stripe_billing.billing_enabled(),
                           units=stripe_billing.units(section), price=stripe_billing.monthly_price(section),
                           yearly_price=stripe_billing.yearly_price(section),
                           yearly=stripe_billing.yearly_available(),
                           per_unit=current_app.config['MEMBERS_PER_UNIT'],
                           # Eine Anfrage an Stripe, nur auf dieser Seite. None = Stripe antwortet nicht
                           invoices=stripe_billing.list_invoices(section),
                           now=datetime.now(), is_global=current_user.is_global_admin(),
                           trial_default=datetime.now() + timedelta(days=current_app.config['TRIAL_DAYS']))


@PORTAL.route('/sektion/<slug>/abrechnung/umstellen', methods=['POST'])
@login_required
def billing_mode(slug):
    """Globaler Admin stellt eine Sektion auf Abrechnung (Testphase bis Datum) oder zurueck"""
    if not current_user.is_global_admin():
        abort(404)
    section = _managed_section(slug)
    if request.form.get('action') == 'free':
        if section.is_paid:
            flash("Solange das Abo läuft, bleibt die Abrechnung an.", 'danger')
        else:
            section.trial_until = None
            section.invoice_paid_until = None
            section.save()
            current_app.logger.warning("Sektion %s ohne Abrechnung, von %s", slug, current_user.email)
            flash(f"{section.name} läuft wieder ohne Abrechnung.", 'success')
        return redirect(url_for('PORTAL.billing', slug=slug))
    try:
        until = datetime.strptime(request.form.get('trial_until') or '', '%Y-%m-%d')
    except ValueError:
        until = None
    if until is None or until.date() < datetime.now().date():
        flash("Bitte ein Datum ab heute für das Ende der Testphase angeben.", 'danger')
        return redirect(url_for('PORTAL.billing', slug=slug))
    # Bis zum Ende des Tages, sonst ist die Sektion schon am Morgen gesperrt
    section.trial_until = until.replace(hour=23, minute=59, second=59)
    section.save()
    current_app.logger.warning("Sektion %s auf Abrechnung, Testphase bis %s, von %s",
                               slug, until.date(), current_user.email)
    flash(f"{section.name} ist auf Abrechnung umgestellt, Testphase bis {until:%d.%m.%Y}.", 'success')
    return redirect(url_for('PORTAL.billing', slug=slug))


@PORTAL.route('/sektion/<slug>/abrechnung/rechnung', methods=['POST'])
@login_required
def invoice_mode(slug):
    """
    Globaler Admin: Sektion zahlt per Rechnung ausserhalb von Stripe und ist bis
    zum Datum freigeschaltet. Leeres Datum beendet das.
    """
    if not current_user.is_global_admin():
        abort(404)
    section = _managed_section(slug)
    value = request.form.get('invoice_paid_until') or ''
    if not value:
        section.invoice_paid_until = None
        section.save()
        current_app.logger.warning("Sektion %s nicht mehr per Rechnung, von %s", slug, current_user.email)
        flash(f"{section.name} zahlt nicht mehr per Rechnung.", 'success')
        return redirect(url_for('PORTAL.billing', slug=slug))
    try:
        until = datetime.strptime(value, '%Y-%m-%d')
    except ValueError:
        flash("Bitte ein gültiges Datum angeben.", 'danger')
        return redirect(url_for('PORTAL.billing', slug=slug))
    section.invoice_paid_until = until.replace(hour=23, minute=59, second=59)
    # Ohne Abrechnung waere das Datum wirkungslos: Abrechnung an, Testphase vorbei
    if section.trial_until is None:
        section.trial_until = datetime.now()
    section.save()
    current_app.logger.warning("Sektion %s per Rechnung bezahlt bis %s, von %s",
                               slug, until.date(), current_user.email)
    flash(f"{section.name} ist per Rechnung bezahlt bis {until:%d.%m.%Y}.", 'success')
    return redirect(url_for('PORTAL.billing', slug=slug))


@PORTAL.route('/sektion/<slug>/abrechnung/abo', methods=['POST'])
@login_required
def checkout(slug):
    """Weiter zu Stripe Checkout"""
    section = _managed_section(slug)
    if section.is_paid or section.paid_by_invoice():
        return redirect(url_for('PORTAL.billing', slug=slug))
    try:
        interval = 'year' if request.form.get('interval') == 'year' else 'month'
        return redirect(stripe_billing.create_checkout(section, current_user, interval), code=303)
    except stripe_billing.BillingError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('PORTAL.billing', slug=slug))


@PORTAL.route('/sektion/<slug>/abrechnung/verwalten', methods=['POST'])
@login_required
def customer_portal(slug):
    """Weiter zum Stripe-Kundenportal"""
    section = _managed_section(slug)
    try:
        return redirect(stripe_billing.create_portal(section), code=303)
    except stripe_billing.BillingError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('PORTAL.billing', slug=slug))


@PORTAL.route('/stripe/webhook', methods=['POST'])
@csrf.exempt
@limiter.exempt
def webhook():
    """Stripe meldet Abo-Aenderungen, nur mit gueltiger Signatur"""
    try:
        event = stripe_billing.verify_webhook(request.get_data(), request.headers.get('Stripe-Signature', ''))
    except stripe_billing.BillingError:
        return {'ok': False}, 400
    stripe_billing.handle_event(event)
    return {'ok': True}

