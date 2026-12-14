"""SCF HTTP control plane for OTP sessions and private downloads."""

from __future__ import annotations

import json
import os
import secrets
from http.cookies import SimpleCookie
from functools import partial

from delivery_repository import PostgresDeliveryRepository
from identity_vault import IdentityVault
from otp_service import OtpService
from private_delivery_api import authenticated_download
from preauth_intent_ticket import verify_intent_ticket
from production_config import load_cos_config, load_delivery_common_config
from production_task_queue import FreeEntitlementUnavailable, PostgresTaskQueue, TaskNotRetryable
from production_session import COOKIE_ATTRIBUTES
from production_session import SessionAuthenticator
from tencent_delivery import TencentCosArtifactStore


SESSION_COOKIE = "research_session"


def _gateway_allowed(event):
    expected = os.environ.get("EDGEONE_GATEWAY_SECRET", "")
    headers = {str(key).lower(): str(value) for key, value in (event.get("headers") or {}).items()}
    supplied = headers.get("x-gateway-secret", "")
    return bool(expected) and secrets.compare_digest(expected, supplied)


def _response(status, body, headers=None):
    return {"statusCode": status, "headers": {"Content-Type": "application/json", **(headers or {})},
            "body": json.dumps(body, ensure_ascii=False, separators=(",", ":"))}


def _body(event):
    try:
        value = json.loads(event.get("body") or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def _session_cookie(event):
    cookie = SimpleCookie(); cookie.load((event.get("headers") or {}).get("cookie", ""))
    return cookie[SESSION_COOKIE].value if SESSION_COOKIE in cookie else ""


def _failure(status, *, code, message, request_id):
    body = {"ok": False, "code": code, "message": message}
    response_headers = {"Cache-Control": "no-store"}
    if request_id:
        body["request_id"] = request_id
        response_headers["X-Request-ID"] = request_id
    return _response(status, body, response_headers)


def _services(path):  # pragma: no cover - real SCF smoke path
    import psycopg
    common = load_delivery_common_config()
    connection = psycopg.connect(common.database_url)
    repository = PostgresDeliveryRepository(connection, common.public_origin)
    vault = IdentityVault(common.identity_secret, repository)
    auth = SessionAuthenticator(connection, common.identity_secret)
    services = {"connection": connection, "auth": auth}
    if path.rstrip("/").endswith("/tasks") or "/tasks/" in path:
        # Keep the owner testing lane server-side. Resolve configured email
        # addresses to the existing verified account IDs through keyed hashes;
        # never expose the allowlist to the browser or write it to request logs.
        owner_emails = [item.strip() for item in
                        os.environ.get("OWNER_UNLIMITED_FAST_EMAILS", "").split(",")
                        if item.strip()]
        owner_user_ids = {
            user_id for email in owner_emails
            if (user_id := repository.user_id_for_email_hash(vault.email_hash(email)))
        }
        services["tasks"] = PostgresTaskQueue(
            connection, owner_unlimited_fast_user_ids=owner_user_ids
        )
    if "/auth/otp/" in path:
        services["otp"] = OtpService(connection, repository, vault, common.identity_secret)
    if path.endswith("/delivery/download"):
        store = TencentCosArtifactStore.from_config(load_cos_config())
        services["download"] = partial(authenticated_download, auth, repository, store)
    return services


def main_handler(event, context=None, *, services=None):
    path = str(event.get("path", ""))
    owned = services is None
    headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
    request_id = headers.get("x-request-id", "")[:80]
    try:
        if owned and not _gateway_allowed(event):
            return _failure(403, code="gateway_invalid", message="请求来源无效", request_id=request_id)
        services = services or _services(path)
        method = str(event.get("httpMethod", "GET")).upper()
        payload = _body(event)
        if method == "GET" and path.rstrip("/").endswith("/health"):
            cursor = services["connection"].cursor()
            cursor.execute("SELECT 1")
            cursor.fetchone()
            return _response(200, {"ok": True, "database": "ok", "worker": "configured"},
                             {"Cache-Control": "no-store"})
        if method == "POST" and path.endswith("/auth/otp/request"):
            # Trust only SCF's connection metadata, never client-supplied X-Forwarded-For.
            source_ip = (headers.get("x-edgeone-client-ip", "") if owned else
                         str((event.get("requestContext") or {}).get("sourceIp", "")))
            if not source_ip:
                raise PermissionError("请求来源无效")
            challenge_id = services["otp"].issue(payload.get("email", ""), source_ip)
            return _response(202, {"ok": True, "challenge_id": challenge_id,
                                   "message": "若地址有效，验证码将很快送达"})
        if method == "POST" and path.endswith("/auth/otp/verify"):
            result = services["otp"].verify(payload.get("challenge_id", ""), payload.get("code", ""))
            cookie = "%s=%s; %s; Max-Age=604800" % (SESSION_COOKIE, result["session_token"], COOKIE_ATTRIBUTES)
            return _response(200, {"ok": True, "csrf_token": result["csrf_token"]}, {"Set-Cookie": cookie})
        if method == "POST" and path.endswith("/auth/logout"):
            services["auth"].authenticate(_session_cookie(event), csrf_token=headers.get("x-csrf-token", ""),
                                          require_csrf=True)
            services["auth"].revoke(_session_cookie(event))
            return _response(200, {"ok": True}, {"Set-Cookie": "%s=; %s; Max-Age=0" % (SESSION_COOKIE, COOKIE_ATTRIBUTES)})
        if method == "POST" and path.rstrip("/").endswith("/tasks"):
            user_id = services["auth"].authenticate(
                _session_cookie(event), csrf_token=headers.get("x-csrf-token", ""), require_csrf=True,
            )
            signing_secret = (services.get("intent_signing_secret") if not owned else
                              os.environ.get("PREAUTH_INTENT_SIGNING_SECRET"))
            if not signing_secret or len(signing_secret) < 32:
                raise RuntimeError("匿名题目凭证密钥未配置")
            try:
                confirmed = verify_intent_ticket(payload.get("intent_ticket"), signing_secret)
            except ValueError as exc:
                raise ValueError("研究方向确认凭证无效或已过期") from exc
            task = services["tasks"].create_task(
                user_id=user_id, topic=confirmed["topic"], tier=confirmed["tier"],
                confirmed_intent=confirmed["intent"],
            )
            return _response(201, {"ok": True, "data": task}, {"Cache-Control": "no-store"})
        if method == "GET" and path.rstrip("/").endswith("/tasks"):
            user_id = services["auth"].authenticate(_session_cookie(event))
            tasks = services["tasks"].recent_tasks(user_id=user_id)
            return _response(200, {"ok": True, "data": tasks}, {"Cache-Control": "no-store"})
        parts = path.strip("/").split("/")
        if method == "POST" and len(parts) >= 3 and parts[-1] == "continue" and parts[-3] == "tasks":
            task_id = parts[-2]
            if task_id.lower() in ("", "null", "undefined"):
                return _response(400, {"ok": False, "code": "task_id_invalid",
                                       "message": "任务编号缺失或无效，请恢复最近任务后继续。"},
                                 {"Cache-Control": "no-store"})
            user_id = services["auth"].authenticate(
                _session_cookie(event), csrf_token=headers.get("x-csrf-token", ""), require_csrf=True,
            )
            task = services["tasks"].continue_after_intent(
                user_id=user_id, task_id=task_id, clarification=payload.get("clarification", ""),
            )
            return _response(202, {"ok": True, "data": task}, {"Cache-Control": "no-store"})
        if method == "POST" and len(parts) >= 3 and parts[-1] == "retry" and parts[-3] == "tasks":
            task_id = parts[-2]
            if task_id.lower() in ("", "null", "undefined"):
                return _response(400, {"ok": False, "code": "task_id_invalid",
                                       "message": "任务编号缺失或无效。"},
                                 {"Cache-Control": "no-store"})
            user_id = services["auth"].authenticate(
                _session_cookie(event), csrf_token=headers.get("x-csrf-token", ""), require_csrf=True,
            )
            task = services["tasks"].retry_failed_task(user_id=user_id, task_id=task_id)
            return _response(202, {"ok": True, "data": task}, {"Cache-Control": "no-store"})
        if method == "GET" and len(parts) >= 3 and parts[-1] == "progress" and parts[-3] == "tasks":
            task_id = parts[-2]
            if task_id.lower() in ("", "null", "undefined"):
                return _response(400, {"ok": False, "code": "task_id_invalid",
                                       "message": "任务编号缺失或无效，请恢复最近任务后继续。"},
                                 {"Cache-Control": "no-store"})
            user_id = services["auth"].authenticate(_session_cookie(event))
            progress = services["tasks"].task_progress(user_id=user_id, task_id=task_id)
            return _response(200, {"ok": True, "data": progress}, {"Cache-Control": "no-store"})
        if method == "GET" and len(parts) >= 3 and parts[-1] == "delivery" and parts[-3] == "tasks":
            task_id = parts[-2]
            if task_id.lower() in ("", "null", "undefined"):
                return _response(400, {"ok": False, "code": "task_id_invalid",
                                       "message": "任务编号缺失或无效，请恢复最近任务后继续。"},
                                 {"Cache-Control": "no-store"})
            user_id = services["auth"].authenticate(_session_cookie(event))
            delivery = services["tasks"].task_delivery(user_id=user_id, task_id=task_id)
            return _response(200, {"ok": True, "data": delivery}, {"Cache-Control": "no-store"})
        if method == "POST" and path.endswith("/delivery/download"):
            url = services["download"](
                session_token=_session_cookie(event), csrf_token=headers.get("x-csrf-token", ""),
                task_id=payload.get("task_id", ""), artifact_id=payload.get("artifact_id", ""),
                filename=payload.get("filename", "delivery"),
            )
            return _response(200, {"ok": True, "download_url": url}, {"Cache-Control": "no-store"})
        return _response(404, {"ok": False, "message": "接口不存在"})
    except FreeEntitlementUnavailable:
        return _failure(403, code="free_entitlement_unavailable",
                        message="该账号当前没有可用的首次免费资格。你已登录；如认为有误，请联系支持。", request_id=request_id)
    except TaskNotRetryable as exc:
        return _failure(409, code="task_not_retryable", message=str(exc), request_id=request_id)
    except PermissionError:
        return _failure(401, code="session_invalid", message="登录会话已失效，请重新验证邮箱。", request_id=request_id)
    except LookupError:
        return _failure(404, code="task_not_found", message="未找到该任务，或当前账号无权访问。", request_id=request_id)
    except ValueError as exc:
        return _failure(401, code="request_invalid", message=str(exc) or "请求参数无效。", request_id=request_id)
    except RuntimeError:
        print(json.dumps({"event": "delivery_http_runtime_error", "request_id": request_id or None}, ensure_ascii=False))
        return _failure(503, code="service_runtime_error", message="生产服务暂时不可用", request_id=request_id)
    except Exception:
        print(json.dumps({"event": "delivery_http_unexpected_error", "request_id": request_id or None}, ensure_ascii=False))
        return _failure(503, code="service_unexpected_error", message="生产服务暂时不可用", request_id=request_id)
    finally:
        if owned and services:
            services["connection"].close()


__all__ = ["SESSION_COOKIE", "main_handler"]
