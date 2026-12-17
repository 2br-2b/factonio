"""Completion-wake subscriptions of the calling chat session to the Cards Factonio creates (as Hermes
`kanban_create` does): `resolve_calling_session_id` and `auto_subscribe_task` (re-exported by `store_kanban`)."""

from __future__ import annotations

from typing import Any, Callable, Optional


def resolve_calling_session_id(explicit: Optional[str] = None) -> Optional[str]:
    """Resolve the active chat session id from explicit kwargs or Hermes session context."""
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    try:
        from gateway.session_context import get_session_env

        for key in ("HERMES_SESSION_CHAT_ID", "HERMES_SESSION_KEY"):
            val = (get_session_env(key, "") or "").strip()
            if val:
                return val
    except Exception:
        pass
    return None


def _auto_subscribe_enabled() -> bool:
    """``kanban.auto_subscribe_on_create`` (default ``True``; an unreadable config keeps the default)."""
    try:
        from hermes_cli.config import load_config_readonly

        kanban = load_config_readonly().get("kanban")
        return bool(kanban.get("auto_subscribe_on_create", True)) if isinstance(kanban, dict) else True
    except Exception:
        return True


def _session_delivery_metadata(env: Callable[[str, str], str], platform: str, thread_id: Optional[str],
                               chat_type: Optional[str]) -> Optional[dict[str, Any]]:
    meta: dict[str, Any] = {k: v for k, v in (
        ("thread_id", thread_id), ("chat_type", chat_type),
        ("scope_id", env("HERMES_SESSION_SCOPE_ID", "")),
        ("parent_chat_id", env("HERMES_SESSION_PARENT_CHAT_ID", "")),
    ) if v}
    if platform.lower() == "telegram" and thread_id and (chat_type or "").lower() in {"dm", "direct", "private"}:
        meta["telegram_dm_topic_reply_fallback"] = True
        if str(thread_id) not in {"", "1"}:
            meta["direct_messages_topic_id"] = str(thread_id)
        message_id = env("HERMES_SESSION_MESSAGE_ID", "")
        if message_id:
            meta["telegram_reply_to_message_id"] = str(message_id)
    return meta or None


def _session_notify_target() -> Optional[dict[str, Any]]:
    """``kanban_db_notify.add_notify_sub`` kwargs for the calling chat session, or ``None`` (CLI / cron / tests).

    Gateway sessions bind ``HERMES_SESSION_PLATFORM`` / ``CHAT_ID``; TUI / desktop sessions only inherit
    ``HERMES_SESSION_KEY`` (``platform="tui"``). ``HERMES_SESSION_ID`` is never a fallback: every CLI run sets it.
    shortcut: a TUI key that went stale after a compaction fork is not re-resolved to the live continuation
    tip (Hermes exposes no public resolver); upgrade once one is public.
    """
    from gateway.session_context import get_session_env as env
    from hermes_cli.profiles import current_profile_name

    platform, chat_id = env("HERMES_SESSION_PLATFORM", ""), env("HERMES_SESSION_CHAT_ID", "")
    if not platform or not chat_id:
        session_key = env("HERMES_SESSION_KEY", "")
        if not session_key:
            return None
        platform, chat_id = "tui", session_key
    chat_type = env("HERMES_SESSION_CHAT_TYPE", "") or None
    thread_id = env("HERMES_SESSION_THREAD_ID", "") or None
    return dict(
        platform=platform, chat_id=chat_id, chat_type=chat_type, thread_id=thread_id,
        user_id=env("HERMES_SESSION_USER_ID", "") or None,
        user_id_alt=env("HERMES_SESSION_USER_ID_ALT", "") or None,
        notifier_profile=env("HERMES_SESSION_PROFILE", "") or current_profile_name("default"),
        delivery_mode="notify+wake" if platform != "tui" else None,
        delivery_metadata=_session_delivery_metadata(env, platform, thread_id, chat_type),
    )


def _subscribe_session(conn: Any, task_id: str) -> bool:
    """Subscribe the calling chat session (idempotent on platform / chat / thread); ``False`` when there is none."""
    if not _auto_subscribe_enabled():
        return False
    target = _session_notify_target()
    if target is None:
        return False
    from hermes_cli import kanban_db_notify as kbn

    if any(sub["platform"] == target["platform"] and sub["chat_id"] == target["chat_id"]
           and (sub["thread_id"] or "") == (target["thread_id"] or "") for sub in kbn.list_notify_subs(conn, task_id)):
        return True
    kbn.add_notify_sub(conn, task_id=task_id, **target)
    return True


def auto_subscribe_task(conn: Any, task_id: str, *, session_id: Optional[str] = None) -> bool:
    """Subscribe the calling chat session to completion/block wakes (matches `kanban_create`)."""
    try:
        if _subscribe_session(conn, task_id):
            return True
    except Exception:
        pass

    # Fallback when called with an explicit session_id outside gateway ContextVars (e.g. API/tests).
    if not session_id:
        return False
    try:
        from hermes_cli import kanban_db_notify as kbn

        chat_id = str(session_id).strip()
        if not chat_id:
            return False
        if any(
            sub["platform"] == "local" and sub["chat_id"] == chat_id
            for sub in kbn.list_notify_subs(conn, task_id)
        ):
            return True
        kbn.add_notify_sub(
            conn,
            task_id=task_id,
            platform="local",
            chat_id=chat_id,
            notifier_profile="default",
            delivery_mode="notify+wake",
        )
        return True
    except Exception:
        return False
