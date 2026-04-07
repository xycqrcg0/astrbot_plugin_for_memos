import base64
import binascii
import mimetypes
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import boto3
import httpx
from botocore.exceptions import BotoCoreError, ClientError

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent


class MemoRichContentBuilder:
    def __init__(self, storage: dict[str, Any] | None):
        self.storage = storage

    def _parse_storage(self) -> dict[str, str] | None:
        if not isinstance(self.storage, dict):
            logger.warning("Storage config must be an object")
            return None

        endpoint = str(self.storage.get("endpoint", "")).strip()
        access_key = str(self.storage.get("access_key", "")).strip()
        secret_key = str(self.storage.get("secret_key", "")).strip()
        bucket = str(self.storage.get("bucket", "")).strip()
        key_prefix = str(self.storage.get("key_prefix") or "").strip("/")
        region = str(self.storage.get("region", "")).strip() or "auto"
        public_base_url = str(self.storage.get("public_base_url", "")).strip()

        missing_fields = [
            name
            for name, value in {
                "endpoint": endpoint,
                "access_key": access_key,
                "secret_key": secret_key,
                "bucket": bucket,
            }.items()
            if not value
        ]
        if missing_fields:
            logger.warning(
                f"Storage config missing required fields: {', '.join(missing_fields)}"
            )
            return None

        return {
            "endpoint": endpoint,
            "access_key": access_key,
            "secret_key": secret_key,
            "bucket": bucket,
            "key_prefix": key_prefix,
            "region": region,
            "public_base_url": public_base_url,
        }

    @staticmethod
    def _guess_ext_from_content_type(content_type: str | None) -> str:
        if not content_type:
            return ".jpg"
        ext = mimetypes.guess_extension(content_type.split(";", 1)[0].strip())
        return ext or ".jpg"

    @staticmethod
    def _guess_ext_from_source(source: str | None) -> str:
        if not source:
            return ".jpg"
        path = urlparse(source).path or source
        suffix = Path(path).suffix.lower()
        return suffix if suffix else ".jpg"

    async def _read_image_bytes(self, image: Comp.Image) -> tuple[bytes, str, str]:
        source = (image.url or image.file or image.path or "").strip()
        if not source:
            raise ValueError("Image component has no valid source")

        if source.startswith("base64://"):
            payload = source.removeprefix("base64://")
            try:
                image_bytes = base64.b64decode(payload)
            except binascii.Error as exc:
                raise ValueError("Invalid base64 image payload") from exc
            return image_bytes, ".jpg", "image/jpeg"

        if source.startswith("http://") or source.startswith("https://"):
            async with httpx.AsyncClient(timeout=20.0) as client:
                response = await client.get(source)
                response.raise_for_status()
            content_type = response.headers.get("content-type", "image/jpeg")
            ext = self._guess_ext_from_content_type(content_type)
            if not ext or ext == ".jpg":
                ext = self._guess_ext_from_source(source)
            return response.content, ext, content_type

        file_path = await image.convert_to_file_path()
        try:
            suffix = Path(file_path).suffix.lower() or ".jpg"
            content_type = mimetypes.guess_type(file_path)[0] or "image/jpeg"
            return Path(file_path).read_bytes(), suffix, content_type
        except OSError as exc:
            raise ValueError(f"Failed to read local image file: {file_path}") from exc

    @staticmethod
    def _extract_images(event: AstrMessageEvent) -> list[Comp.Image]:
        images: list[Comp.Image] = []
        for comp in event.get_messages():
            if isinstance(comp, Comp.Image):
                images.append(comp)
        return images

    @staticmethod
    def _build_r2_key(key_prefix: str, ext: str) -> str:
        filename = f"{uuid.uuid4().hex}{ext}"
        if not key_prefix:
            return filename
        return f"{key_prefix.rstrip('/')}/{filename}"

    @staticmethod
    def _upload_to_r2(
        storage: dict[str, str], key: str, payload: bytes, content_type: str
    ) -> str:
        endpoint_url = storage["endpoint"]
        access_key_id = storage["access_key"]
        secret_access_key = storage["secret_key"]
        bucket = storage["bucket"]
        region = storage["region"]
        public_base_url = storage["public_base_url"]

        try:
            s3 = boto3.client(
                service_name="s3",
                endpoint_url=endpoint_url,
                aws_access_key_id=access_key_id,
                aws_secret_access_key=secret_access_key,
                region_name=region,
            )
            s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=payload,
                ContentType=content_type,
            )
        except (ClientError, BotoCoreError) as exc:
            raise RuntimeError(f"Failed to upload object to R2, key={key}") from exc

        if public_base_url:
            return f"{public_base_url.rstrip('/')}/{key}"
        return f"{endpoint_url.rstrip('/')}/{bucket}/{key}"

    async def upload_images(self, event: AstrMessageEvent) -> list[str]:
        urls: list[str] = []
        images = self._extract_images(event)
        if not images:
            return urls

        storage = self._parse_storage()
        if storage is None:
            logger.warning("Storage is not configured, image upload is skipped")
            return urls

        key_prefix = storage["key_prefix"]
        for index, image in enumerate(images, start=1):
            try:
                payload, ext, content_type = await self._read_image_bytes(image)
                key = self._build_r2_key(key_prefix, ext)
                url = self._upload_to_r2(storage, key, payload, content_type)
                urls.append(url)
            except ValueError as exc:
                image_source = image.url or image.file or image.path or "<empty>"
                logger.warning(
                    f"Skip image #{index}, invalid image data from {image_source}: {exc}"
                )
            except httpx.HTTPError as exc:
                image_source = image.url or image.file or image.path or "<empty>"
                logger.warning(
                    f"Skip image #{index}, failed to download from {image_source}: {exc}"
                )
            except RuntimeError as exc:
                logger.warning(f"Skip image #{index}, R2 upload failed: {exc}")
            except Exception as exc:
                logger.warning(f"Skip image #{index}, unexpected error: {exc}")

        return urls
