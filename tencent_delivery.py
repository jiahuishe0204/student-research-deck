"""Tencent SES and COS adapters for private customer delivery.

Imports are lazy so offline tests and the public demo never require cloud SDKs.
Callers remain responsible for task ownership checks before requesting a URL.
"""

from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import quote
from dataclasses import dataclass


ALLOWED_KINDS = frozenset({"otp", "completed", "expiry"})
MAIL_SUBJECTS = {
    "otp": "调研交付台｜登录验证码",
    "completed": "调研交付台｜调研内容已完成",
    "expiry": "调研交付台｜交付文件即将到期",
}
CONTENT_TYPES = frozenset({"application/pdf", "text/markdown; charset=utf-8", "application/json"})
OBJECT_KEY_RE = re.compile(r"deliveries/[A-Za-z0-9_-]{8,80}/[A-Za-z0-9_-]{8,80}\.[a-z0-9]{1,8}\Z")


def _valid_key(key):
    if not OBJECT_KEY_RE.fullmatch(str(key)):
        raise ValueError("对象键无效")


def private_object_key(task_id, artifact_id, extension):
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", str(task_id)):
        raise ValueError("任务标识无效")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", str(artifact_id)):
        raise ValueError("产物标识无效")
    if not re.fullmatch(r"[a-z0-9]{1,8}", str(extension)):
        raise ValueError("文件扩展名无效")
    return "deliveries/%s/%s.%s" % (task_id, artifact_id, extension)


@dataclass(frozen=True)
class StoredArtifact:
    key: str
    sha256: str
    size_bytes: int
    etag: str


class SesDeliveryUncertain(RuntimeError):
    ambiguous_delivery = True

    def __init__(self, cause):
        super().__init__("SES 请求结果不确定")
        self.error_code = type(cause).__name__


class TencentSesMailer:
    def __init__(self, client, from_address, template_ids):
        self.client = client
        self.from_address = from_address
        self.template_ids = dict(template_ids)

    @classmethod
    def from_config(cls, config):  # pragma: no cover - exercised in cloud smoke test
        from tencentcloud.common import credential
        from tencentcloud.ses.v20201002 import ses_client
        cred = credential.Credential(config.ses_secret_id, config.ses_secret_key,
                                     token=config.ses_session_token or None)
        return cls(ses_client.SesClient(cred, config.ses_region), config.email_from, {
            "otp": config.ses_template_otp,
            "completed": config.ses_template_completed,
            "expiry": config.ses_template_expiry,
        })

    def send_template(self, kind, destination, variables):
        if kind not in ALLOWED_KINDS or kind not in self.template_ids:
            raise ValueError("邮件模板类型无效")
        if not isinstance(destination, str) or len(destination) > 254 or "@" not in destination:
            raise ValueError("收件地址无效")
        safe = {str(key): str(value) for key, value in dict(variables).items()}
        if any(len(value) > 500 for value in safe.values()):
            raise ValueError("邮件模板变量过长")
        if hasattr(self.client, "send_email"):
            try:
                response = self.client.send_email({
                    "from": self.from_address, "destination": destination,
                    "subject": MAIL_SUBJECTS[kind],
                    "template_id": int(self.template_ids[kind]), "variables": safe,
                })
            except Exception as exc:
                marker = (type(exc).__name__ + " " + str(exc)).lower()
                if any(term in marker for term in ("timeout", "connection", "socket", "closed")):
                    raise SesDeliveryUncertain(exc) from exc
                raise
            return {"message_id": str(response["message_id"]), "request_id": str(response["request_id"])}
        try:
            from tencentcloud.ses.v20201002 import models
            request = models.SendEmailRequest()
            request.FromEmailAddress = self.from_address
            request.Subject = MAIL_SUBJECTS[kind]
            request.Destination = [destination]
            template = models.Template()
            template.TemplateID = int(self.template_ids[kind])
            template.TemplateData = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
            request.Template = template
            try:
                response = self.client.SendEmail(request)
            except Exception as exc:
                marker = (type(exc).__name__ + " " + str(exc)).lower()
                if any(term in marker for term in ("timeout", "connection", "socket", "closed")):
                    raise SesDeliveryUncertain(exc) from exc
                raise
            return {"message_id": str(response.MessageId), "request_id": str(response.RequestId)}
        except ImportError as exc:
            raise RuntimeError("生产环境缺少腾讯 SES SDK") from exc


class TencentCosArtifactStore:
    def __init__(self, client, bucket, session_token=None):
        self.client = client
        self.bucket = bucket
        self._session_token = session_token

    @classmethod
    def from_config(cls, config):  # pragma: no cover - exercised in cloud smoke test
        from qcloud_cos import CosConfig, CosS3Client
        cos_config = CosConfig(Region=config.cos_region, SecretId=config.cos_secret_id,
                               SecretKey=config.cos_secret_key,
                               Token=config.cos_session_token or None, Scheme="https")
        return cls(CosS3Client(cos_config), config.cos_bucket, config.cos_session_token or None)

    def upload(self, key, body, content_type):
        _valid_key(key)
        if content_type not in CONTENT_TYPES:
            raise ValueError("交付文件类型无效")
        payload = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        if not payload or len(payload) > 50 * 1024 * 1024:
            raise ValueError("交付文件大小无效")
        digest = hashlib.sha256(payload).hexdigest()
        response = self.client.put_object(
            Bucket=self.bucket, Key=key, Body=payload, ContentType=content_type,
            # qcloud_cos maps Metadata keys directly to request headers; COS
            # custom metadata requires the x-cos-meta- prefix explicitly.
            ServerSideEncryption="AES256", Metadata={"x-cos-meta-sha256": digest},
        )
        return StoredArtifact(key, digest, len(payload), str(response.get("ETag", "")).strip('"'))

    def signed_download(self, key, filename, expires_seconds=600):
        _valid_key(key)
        if not 30 <= int(expires_seconds) <= 600:
            raise ValueError("下载链接有效期必须为30—600秒")
        safe_name = re.sub(r"[\r\n\\/]+", "_", str(filename)).strip()[:100] or "delivery"
        disposition = "attachment; filename*=UTF-8''%s" % quote(safe_name, safe="._-")
        params = {"response-content-disposition": disposition}
        if self._session_token:
            params["x-cos-security-token"] = self._session_token
        return self.client.get_presigned_download_url(
            Bucket=self.bucket, Key=key,
            Params=params,
            Expired=int(expires_seconds),
        )

    def stat(self, key):
        _valid_key(key)
        response = self.client.head_object(Bucket=self.bucket, Key=key)
        metadata = response.get("Metadata") or {}
        headers = {str(name).lower(): value for name, value in response.items()}
        metadata = {str(name).lower(): value for name, value in metadata.items()}
        return {
            # qcloud_cos.head_object returns raw HTTP headers, including
            # x-cos-meta-* fields, rather than an S3-style Metadata mapping.
            "sha256": metadata.get("sha256") or headers.get("x-cos-meta-sha256"),
            "size_bytes": int(headers.get("content-length", response.get("ContentLength", -1))),
            "content_type": headers.get("content-type", response.get("ContentType")),
            "encryption": headers.get("x-cos-server-side-encryption") or response.get("ServerSideEncryption"),
            "etag": str(headers.get("etag", "")).strip('"'),
        }

    def stat_or_none(self, key):
        try:
            return self.stat(key)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404 or isinstance(exc, FileNotFoundError):
                return None
            raise

    def signed_download_before(self, key, filename, expires_at, now):
        remaining = int((expires_at - now).total_seconds())
        if remaining < 30:
            raise PermissionError("交付文件已到期或即将到期")
        return self.signed_download(key, filename, min(600, remaining))

    def delete(self, key):
        _valid_key(key)
        self.client.delete_object(Bucket=self.bucket, Key=key)


__all__ = ["SesDeliveryUncertain", "StoredArtifact", "TencentSesMailer", "TencentCosArtifactStore", "private_object_key"]
