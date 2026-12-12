"""Команды доступа: ``/promo``, ``/plan``, ``/quota``, ``/grant``.

Роутер вызывается гейтвеем до модельного хода и не списывает ``msg``.
Владельческие команды (``/grant``) проверяются по списку ``owners`` из
``quotas.yaml``; остальные команды доступны любому авторизованному
пользователю.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

from prokop.logging_setup import get_logger
from prokop_access.promo.service import PromoService
from prokop_access.quota.check import QuotaGuard
from prokop_access.quota.policy import next_reset, resolve_timezone
from prokop.timeutil import utcnow

log = get_logger("promo.commands")

#: Ресурсы, на которые владелец может начислить бонус.
GRANT_RESOURCES = ("msg", "heavy", "doc", "cost")


@dataclass(frozen=True)
class CommandRequest:
    """Разобранная команда: имя и аргументы."""

    name: str
    args: tuple[str, ...]


def parse_command(text: str) -> Optional[CommandRequest]:
    """Разобрать ``/promo PRK-ART-7K2Q``; ``None`` — это не наша команда."""
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped[1:].split()
    if not parts:
        return None
    name = parts[0].lower()
    args = tuple(parts[1:])
    # Код может прийти вместе с первым сообщением: ``/start PRK-ART-7K2Q``.
    if name == "start" and args and "PRK" in args[0].upper():
        return CommandRequest(name="promo", args=args)
    if name not in ("promo", "plan", "quota", "grant"):
        return None
    return CommandRequest(name=name, args=args)


class AccessCommands:
    """Обработчик команд плана, квот и промокодов."""

    def __init__(
        self,
        promo: PromoService,
        quota: QuotaGuard,
        *,
        owners: Optional[Iterable[str]] = None,
        clock=None,
        audit: Optional[object] = None,
    ) -> None:
        self.promo = promo
        self.quota = quota
        self._owners = set(owners or ()) | set(promo.policy.owners)
        self._clock = clock or utcnow
        #: Журнал безопасности: владельческое начисление попадает в аудит.
        self._audit = audit

    def _audit_log(self):
        if self._audit is not None:
            return self._audit
        from prokop.security.audit import get_audit

        self._audit = get_audit()
        return self._audit

    def is_owner(self, user_key: str) -> bool:
        return user_key in self._owners or self.promo.policy.is_owner(user_key)

    def handle(
        self, text: str, *, platform: str, user_id: str
    ) -> Optional[str]:
        """Обработать команду; ``None``, если текст — не команда доступа."""
        request = parse_command(text)
        if request is None:
            return None
        user_key = f"{platform}:{user_id}"
        if request.name == "promo":
            return self._promo(request.args, platform, user_id, user_key)
        if request.name == "plan":
            return self._plan(user_key)
        if request.name == "quota":
            return self._quota(user_key)
        return self._grant(request.args, user_key)

    # --- команды ----------------------------------------------------------

    def _promo(
        self,
        args: tuple[str, ...],
        platform: str,
        user_id: str,
        user_key: str,
    ) -> str:
        if not args:
            return "Формат: /promo PRK-ART-7K2Q"
        result = self.promo.activate(args[0], platform, user_id)
        if not result.ok:
            return result.message
        # После активации показываем план и остатки, чтобы не гонять /plan.
        info = self.promo.plan_for(user_key)
        quota = self.quota.format_state(user_key, plan=info.plan)
        return f"{result.message}\n{quota}"

    def _plan(self, user_key: str) -> str:
        info = self.promo.plan_for(user_key)
        lines = [info.describe()]
        status = self.promo.campaign_status()
        if status.level in ("alert", "stop", "freeze"):
            lines.append(
                f"Бюджет кампании: {status.spend:.0f} из {status.budget:.0f} ₽ "
                f"({status.level})."
            )
        return "\n".join(lines)

    def _quota(self, user_key: str) -> str:
        return self.quota.format_state(user_key)

    def _grant(self, args: tuple[str, ...], owner_key: str) -> str:
        if not self.is_owner(owner_key):
            return "Команда доступна только владельцу."
        if len(args) != 3:
            return "Формат: /grant <user> <msg|heavy|doc|cost> <n>"
        target, resource, amount_raw = args
        if ":" not in target:
            target = f"{owner_key.split(':', 1)[0]}:{target}"
        resource = resource.lower()
        if resource not in GRANT_RESOURCES:
            return f"Ресурс должен быть одним из: {', '.join(GRANT_RESOURCES)}."
        try:
            amount = float(amount_raw.replace(",", "."))
        except ValueError:
            return "Количество должно быть числом."
        if amount <= 0:
            return "Количество должно быть больше нуля."
        now = self._clock()
        tz = resolve_timezone(self.promo.policy.timezone)
        reset = next_reset("month", now, self.promo.policy.timezone)
        expires = reset.astimezone(tz)
        self.quota.store.add_grant(
            target,
            resource,
            amount,
            expires_at=reset,
            reason="grant by owner",
            created_by=owner_key,
        )
        self._audit_log().record_action(
            "quota.grant",
            actor=owner_key,
            subject=target,
            details={
                "resource": resource,
                "amount": amount,
                "expires_at": reset.isoformat(),
            },
        )
        return (
            f"Начислено: {target} — {resource} +{amount:g} "
            f"до {expires.strftime('%d.%m.%Y')} 00:00."
        )
