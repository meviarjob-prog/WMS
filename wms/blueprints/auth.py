import hashlib
import hmac
import secrets

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from ..extensions import db
from ..models import AppSetting, FULFILLMENT_SECTIONS, MVB_ROLES, SECTIONS, User, Warehouse

bp = Blueprint("auth", __name__)
NEW_YEAR_THEME_KEY = "new_year_theme_enabled"
PASSWORDLESS_LOGIN_KEY_PREFIX = "passwordless_login_"


def _passwordless_login_key(user_id):
    return f"{PASSWORDLESS_LOGIN_KEY_PREFIX}{user_id}"


def _passwordless_token_digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("main.index"))

    if request.method == "GET":
        return render_template("auth/login.html")

    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")

    user = User.query.filter_by(username=username).first()
    if not user or not user.is_active_user or not user.check_password(password):
        flash("Неверный логин или пароль", "danger")
        return render_template("auth/login.html", username=username)
    if user.is_mvb_user():
        flash("Это учетная запись МВБ Логистики — войдите через её страницу входа", "warning")
        return redirect(url_for("mvb.login"))

    login_user(user, remember=True)
    session["session_version"] = user.session_version or 0
    next_url = request.args.get("next")
    return redirect(next_url or url_for("main.index"))


@bp.route("/login/passwordless/<int:user_id>/<token>")
def passwordless_login(user_id, token):
    """Вход по персональной секретной ссылке без ввода пароля.

    В базе хранится только SHA-256 токена, поэтому из резервной копии БД
    нельзя получить рабочую ссылку. Ссылка действует только для активной
    учетной записи основной WMS; ее можно перевыпустить или отключить в
    настройках пользователей.
    """
    user = db.session.get(User, user_id)
    setting = db.session.get(AppSetting, _passwordless_login_key(user_id))
    valid = (
        user is not None
        and user.is_active_user
        and not user.is_mvb_user()
        and setting is not None
        and bool(setting.value)
        and hmac.compare_digest(setting.value, _passwordless_token_digest(token))
    )
    if not valid:
        flash("Ссылка для входа недействительна или отключена", "danger")
        return redirect(url_for("auth.login"))

    login_user(user, remember=True)
    session["session_version"] = user.session_version or 0
    return redirect(url_for("main.index"))


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    flash("Вы вышли из системы", "success")
    return redirect(url_for("auth.login"))


def _require_admin():
    if not current_user.is_admin:
        flash("Доступно только администраторам", "danger")
        return False
    return True


@bp.route("/users")
@login_required
def users():
    """Страница «Настройки» администратора: управление пользователями и
    доступом к разделам, плюс получатели и отправитель для стикеров
    отправления перемещений (см. warehouses.update_recipient и
    movement.update_shipping_label_sender) — все административные
    настройки в одном месте, вместо разбросанных по разным разделам."""
    if not _require_admin():
        return redirect(url_for("main.index"))
    from .movement import get_shipping_label_sender_override

    # Пользователи МВБ Логистики управляются в своем разделе (/mvb/admin/users).
    all_users = (
        User.query.filter(User.role.notin_(list(MVB_ROLES)))
        .order_by(User.username).all()
    )
    warehouses = Warehouse.query.order_by(Warehouse.code).all()
    passwordless_user_ids = {
        int(row.key.removeprefix(PASSWORDLESS_LOGIN_KEY_PREFIX))
        for row in AppSetting.query.filter(
            AppSetting.key.like(f"{PASSWORDLESS_LOGIN_KEY_PREFIX}%")
        ).all()
        if row.key.removeprefix(PASSWORDLESS_LOGIN_KEY_PREFIX).isdigit() and row.value
    }

    return render_template(
        "auth/users.html",
        users=all_users,
        sections=SECTIONS,
        warehouses=warehouses,
        shipping_label_sender=get_shipping_label_sender_override(),
        passwordless_user_ids=passwordless_user_ids,
        generated_passwordless_login=session.pop("generated_passwordless_login", None),
    )


@bp.route("/users/<int:user_id>/passwordless-login", methods=["POST"])
@login_required
def update_passwordless_login(user_id):
    """Создает новую либо отключает существующую ссылку входа без пароля."""
    if not _require_admin():
        return redirect(url_for("main.index"))

    user = User.query.get_or_404(user_id)
    if user.is_mvb_user():
        flash("Для пользователей МВБ используется отдельная страница входа", "danger")
        return redirect(url_for("auth.users"))

    key = _passwordless_login_key(user.id)
    setting = db.session.get(AppSetting, key)
    if request.form.get("action") == "revoke":
        if setting is not None:
            db.session.delete(setting)
            db.session.commit()
        flash(f"Вход без пароля для «{user.username}» отключен", "success")
        return redirect(url_for("auth.users"))

    token = secrets.token_urlsafe(32)
    if setting is None:
        setting = AppSetting(key=key)
        db.session.add(setting)
    setting.value = _passwordless_token_digest(token)
    db.session.commit()

    path = url_for("auth.passwordless_login", user_id=user.id, token=token)
    public_url = current_app.config.get("WMS_PUBLIC_URL", "").rstrip("/")
    session["generated_passwordless_login"] = {
        "user_id": user.id,
        "username": user.username,
        "url": f"{public_url}{path}" if public_url else url_for(
            "auth.passwordless_login", user_id=user.id, token=token, _external=True
        ),
    }
    flash(f"Новая ссылка для «{user.username}» создана; прежняя ссылка отключена", "success")
    return redirect(url_for("auth.users"))


@bp.route("/settings/new-year-theme", methods=["POST"])
@login_required
def update_new_year_theme():
    """Включает или отключает сезонное оформление во всей основной WMS."""
    if not _require_admin():
        return redirect(url_for("main.index"))

    enabled = request.form.get("enabled") == "on"
    setting = db.session.get(AppSetting, NEW_YEAR_THEME_KEY)
    if setting is None:
        setting = AppSetting(key=NEW_YEAR_THEME_KEY)
        db.session.add(setting)
    setting.value = "1" if enabled else "0"
    db.session.commit()
    flash(
        f"Новогоднее оформление {'включено' if enabled else 'отключено'}",
        "success",
    )
    return redirect(url_for("auth.users"))


@bp.route("/users/create", methods=["POST"])
@login_required
def create_user():
    if not _require_admin():
        return redirect(url_for("main.index"))

    username = request.form.get("username", "").strip()
    full_name = request.form.get("full_name", "").strip()
    is_admin = request.form.get("is_admin") == "on"
    shift_minutes = request.form.get("shift_minutes", type=int) or 480
    role = request.form.get("role", "warehouse")
    warehouse_id = request.form.get("warehouse_id", type=int)
    if role not in ("warehouse", "production", "logist", "fulfillment"):
        role = "warehouse"

    if not username:
        flash("Укажите логин", "danger")
        return redirect(url_for("auth.users"))

    if role == "fulfillment" and not warehouse_id:
        flash("Для роли «Фулфилмент» нужно выбрать склад", "danger")
        return redirect(url_for("auth.users"))

    if User.query.filter_by(username=username).first():
        flash(f"Пользователь '{username}' уже существует", "danger")
        return redirect(url_for("auth.users"))

    temp_password = secrets.token_urlsafe(6)
    user = User(
        username=username,
        full_name=full_name,
        is_admin=is_admin,
        shift_minutes=shift_minutes,
        role=role,
        warehouse_id=warehouse_id,
        # Фулфилмент: приемка и перемещения своего склада плюс просмотр общей
        # номенклатуры (см. User.is_fulfillment_only и FULFILLMENT_SECTIONS) —
        # остальные разделы закрыты этим же точечным механизмом, что и у
        # обычных пользователей с allowed_sections.
        allowed_sections=",".join(FULFILLMENT_SECTIONS) if role == "fulfillment" else None,
    )
    user.set_password(temp_password)
    db.session.add(user)
    db.session.commit()

    flash(
        f"Пользователь «{username}» создан. Временный пароль: {temp_password} "
        f"— сообщите его пользователю, он сможет сменить пароль после входа.",
        "success",
    )
    return redirect(url_for("auth.users"))


@bp.route("/users/<int:user_id>/toggle-admin", methods=["POST"])
@login_required
def toggle_admin(user_id):
    """Права администратора (полный доступ ко всем разделам и функциям
    независимо от role/allowed_sections, см. User.is_admin) — раньше
    ставились только при создании пользователя (чекбокс в форме выше),
    поменять их существующему пользователю было нельзя вообще. Нельзя
    менять собственные права — этим гарантируется, что администратор,
    выполняющий действие, сам остается администратором, то есть хотя бы
    один администратор в системе есть всегда."""
    if not _require_admin():
        return redirect(url_for("main.index"))

    user = User.query.get_or_404(user_id)
    if user.id == current_user.id:
        flash("Нельзя изменить права администратора у самого себя — попросите другого администратора", "danger")
        return redirect(url_for("auth.users"))

    user.is_admin = not user.is_admin
    db.session.commit()
    flash(
        f"Права администратора для «{user.username}» {'выданы' if user.is_admin else 'сняты'}",
        "success",
    )
    return redirect(url_for("auth.users"))


@bp.route("/users/<int:user_id>/shift-minutes", methods=["POST"])
@login_required
def update_shift_minutes(user_id):
    """Плановая длительность смены (мин) — используется для расчета
    эффективности в отчете модуля «Производство»."""
    if not _require_admin():
        return redirect(url_for("main.index"))

    user = User.query.get_or_404(user_id)
    shift_minutes = request.form.get("shift_minutes", type=int)
    if not shift_minutes or shift_minutes <= 0:
        flash("Укажите корректную длительность смены в минутах", "danger")
        return redirect(url_for("auth.users"))

    user.shift_minutes = shift_minutes
    db.session.commit()
    flash(f"Плановая смена для «{user.username}» обновлена: {shift_minutes} мин", "success")
    return redirect(url_for("auth.users"))


@bp.route("/users/<int:user_id>/role", methods=["POST"])
@login_required
def update_role(user_id):
    """Роль ограничивает доступ: "production" видит только сканирование ЧЗ
    на производстве, "logist" — только перемещения, ожидающие транспорт,
    "fulfillment" — только приемку и перемещения своего склада, ничего
    больше (проверяется в before_request/allowed_sections)."""
    if not _require_admin():
        return redirect(url_for("main.index"))

    user = User.query.get_or_404(user_id)
    role = request.form.get("role", "warehouse")
    if role not in ("warehouse", "production", "logist", "fulfillment"):
        flash("Некорректная роль", "danger")
        return redirect(url_for("auth.users"))

    if user.id == current_user.id and role in ("production", "logist", "fulfillment") and not user.is_admin:
        flash("Нельзя ограничить самого себя до этой роли", "danger")
        return redirect(url_for("auth.users"))

    if role == "fulfillment" and not user.warehouse_id:
        flash("Для роли «Фулфилмент» у пользователя должен быть выбран склад", "danger")
        return redirect(url_for("auth.users"))

    user.role = role
    if role == "fulfillment":
        user.allowed_sections = ",".join(FULFILLMENT_SECTIONS)
    db.session.commit()
    flash(f"Роль для «{user.username}» обновлена", "success")
    return redirect(url_for("auth.users"))


@bp.route("/users/<int:user_id>/sections", methods=["POST"])
@login_required
def update_sections(user_id):
    """Точечный доступ к разделам (см. User.allowed_sections) — отдельно от
    role: и "warehouse", и "production" по факту не используют этот
    механизм для production (там доступ и так ограничен одним разделом),
    но поле физически применимо к любому не-админу."""
    if not _require_admin():
        return redirect(url_for("main.index"))

    user = User.query.get_or_404(user_id)
    mode = request.form.get("mode", "full")
    if mode == "full":
        user.allowed_sections = None
    else:
        selected = [code for code, _ in SECTIONS if request.form.get(f"section_{code}") == "on"]
        user.allowed_sections = ",".join(selected) if selected else "none"
    # Отдельная от режима доступа к разделам галочка — можно запретить
    # редактирование номенклатуры и при "полном доступе ко всем разделам"
    # (просмотр номенклатуры при этом остается).
    user.nomenclature_edit_allowed = request.form.get("nomenclature_edit") == "on"
    user.warehouse_mapping_allowed = request.form.get("warehouse_mapping") == "on"
    user.invoice_receiving_view_allowed = request.form.get("invoice_receiving_view") == "on"
    user.movement_view_allowed = request.form.get("movement_view") == "on"
    user.movement_complete_allowed = request.form.get("movement_complete") == "on"
    user.movement_receive_allowed = request.form.get("movement_receive") == "on"
    user.management_dashboard_allowed = request.form.get("management_dashboard") == "on"
    db.session.commit()
    flash(f"Доступ к разделам для «{user.username}» обновлен", "success")
    return redirect(url_for("auth.users"))


@bp.route("/users/<int:user_id>/warehouse", methods=["POST"])
@login_required
def update_warehouse(user_id):
    """Рабочий склад выбирает только администратор, в том числе для себя."""
    if not _require_admin():
        return redirect(url_for("main.index"))
    user = User.query.get_or_404(user_id)
    warehouse_id = request.form.get("warehouse_id", type=int)
    if warehouse_id and not Warehouse.query.filter_by(id=warehouse_id, is_active=True).first():
        flash("Выбранный склад не найден или отключен", "danger")
        return redirect(url_for("auth.users"))
    user.warehouse_id = warehouse_id
    db.session.commit()
    flash(f"Рабочий склад для «{user.username}» обновлен", "success")
    return redirect(url_for("auth.users"))


@bp.route("/users/<int:user_id>/toggle", methods=["POST"])
@login_required
def toggle_user(user_id):
    if not _require_admin():
        return redirect(url_for("main.index"))

    user = User.query.get_or_404(user_id)
    if user.id == current_user.id:
        flash("Нельзя отключить самого себя", "danger")
        return redirect(url_for("auth.users"))

    user.is_active_user = not user.is_active_user
    db.session.commit()
    return redirect(url_for("auth.users"))


@bp.route("/users/<int:user_id>/reset-password", methods=["POST"])
@login_required
def reset_password(user_id):
    if not _require_admin():
        return redirect(url_for("main.index"))

    user = User.query.get_or_404(user_id)
    temp_password = secrets.token_urlsafe(6)
    user.set_password(temp_password)
    db.session.commit()
    flash(f"Новый временный пароль для «{user.username}»: {temp_password}", "success")
    return redirect(url_for("auth.users"))


@bp.route("/users/<int:user_id>/set-password", methods=["POST"])
@login_required
def set_password(user_id):
    """В отличие от reset_password (случайный временный пароль), здесь
    администратор задает пароль сам — например, чтобы сразу сообщить
    пользователю знакомый ему пароль."""
    if not _require_admin():
        return redirect(url_for("main.index"))

    user = User.query.get_or_404(user_id)
    new_password = request.form.get("password", "")
    if len(new_password) < 4:
        flash("Пароль слишком короткий (минимум 4 символа)", "danger")
        return redirect(url_for("auth.users"))

    user.set_password(new_password)
    db.session.commit()
    flash(f"Пароль для «{user.username}» изменен", "success")
    return redirect(url_for("auth.users"))


@bp.route("/users/<int:user_id>/username", methods=["POST"])
@login_required
def update_username(user_id):
    if not _require_admin():
        return redirect(url_for("main.index"))

    user = User.query.get_or_404(user_id)
    new_username = request.form.get("username", "").strip()
    if not new_username:
        flash("Укажите логин", "danger")
        return redirect(url_for("auth.users"))

    if User.query.filter(User.username == new_username, User.id != user.id).first():
        flash(f"Логин «{new_username}» уже занят", "danger")
        return redirect(url_for("auth.users"))

    old_username = user.username
    user.username = new_username
    db.session.commit()
    flash(f"Логин «{old_username}» изменен на «{new_username}»", "success")
    return redirect(url_for("auth.users"))


@bp.route("/users/<int:user_id>/delete", methods=["POST"])
@login_required
def delete_user(user_id):
    """Удаляет пользователя целиком (не путать с toggle_user — тем
    отключают вход, оставляя историю документов при авторе). В документах,
    где этот пользователь был автором, поле "Автор" после удаления просто
    станет пустым — сами документы никуда не деваются (created_by_id везде
    nullable и во всех шаблонах отображается через "{% if doc.created_by %}",
    без него не отображается)."""
    if not _require_admin():
        return redirect(url_for("main.index"))

    user = User.query.get_or_404(user_id)
    if user.id == current_user.id:
        flash("Нельзя удалить самого себя", "danger")
        return redirect(url_for("auth.users"))

    username = user.username
    db.session.delete(user)
    db.session.commit()
    flash(f"Пользователь «{username}» удален", "success")
    return redirect(url_for("auth.users"))


@bp.route("/users/<int:user_id>/revoke-sessions", methods=["POST"])
@login_required
def revoke_sessions(user_id):
    """Завершает ранее выданные сессии пользователя.

    Для самого администратора сохраняем текущий вход, поэтому кнопка на его
    строке действительно завершает сессии только на других устройствах.
    Для другого пользователя завершаются все его текущие входы.
    """
    if not _require_admin():
        return redirect(url_for("main.index"))

    user = User.query.get_or_404(user_id)
    user.session_version = (user.session_version or 0) + 1
    db.session.commit()

    if user.id == current_user.id:
        session["session_version"] = user.session_version
        flash("Сессии администратора на других устройствах завершены", "success")
    else:
        flash(f"Все активные сессии пользователя «{user.username}» завершены", "success")
    return redirect(url_for("auth.users"))


@bp.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "GET":
        return render_template("auth/change_password.html")

    current_password = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    new_password2 = request.form.get("new_password2", "")

    if not current_user.check_password(current_password):
        flash("Текущий пароль указан неверно", "danger")
        return render_template("auth/change_password.html")

    if len(new_password) < 4:
        flash("Новый пароль слишком короткий (минимум 4 символа)", "danger")
        return render_template("auth/change_password.html")

    if new_password != new_password2:
        flash("Пароли не совпадают", "danger")
        return render_template("auth/change_password.html")

    current_user.set_password(new_password)
    db.session.commit()
    flash("Пароль изменен", "success")
    return redirect(url_for("main.index"))
