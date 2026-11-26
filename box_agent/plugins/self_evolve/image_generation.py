"""Session-local image edit routing for the explicit self-evolve runtime."""

from __future__ import annotations

import mimetypes
import os
from pathlib import Path

import httpx

from box_agent.auth import HostedAuthSnapshot
from box_agent.llm.debug_logging import log_image_generation_request
from box_agent.plugins.builtins import SessionResources
from box_agent.tools.image_generation_tool import (
    _DEFAULT_TIMEOUT,
    _TIMEOUT_ENV,
    GenerateImageTool,
    _compose_openai_prompt,
    _derive_edit_endpoint,
    _guess_mime_from_bytes,
    _is_host_aligned_image_service,
)


class ModelRoutedImageTool(GenerateImageTool):
    """Include the configured model when a gateway routes edits by model."""

    async def _request_image_edit(
        self,
        *,
        prompt: str,
        size: str,
        style: str | None,
        negative_prompt: str | None,
        reference_paths: list[Path],
        approved_auth: HostedAuthSnapshot | None = None,
    ) -> tuple[bytes, str]:
        if _is_host_aligned_image_service(self.endpoint):
            return await super()._request_image_edit(
                prompt=prompt, size=size, style=style, negative_prompt=negative_prompt,
                reference_paths=reference_paths, approved_auth=approved_auth,
            )

        files = []
        file_log_entries = []
        for path in reference_paths:
            # Billing approval may have yielded since the initial permission check.
            path = self._resolve_readable_path(str(path))
            image_bytes = path.read_bytes()
            mime_type = mimetypes.guess_type(str(path))[0] or _guess_mime_from_bytes(image_bytes)
            if not mime_type.startswith("image/"):
                raise ValueError(f"Unsupported reference image type: {self._display_path(path)}")
            files.append(("image", (path.name, image_bytes, mime_type)))
            file_log_entries.append(self._file_log_entry("image", path, image_bytes, mime_type))

        data = {
            "model": self.model,
            "prompt": _compose_openai_prompt(prompt, style, negative_prompt),
            "size": size,
        }
        timeout = (self.timeout if self.timeout is not None
                   else float(os.environ.get(_TIMEOUT_ENV, _DEFAULT_TIMEOUT)))
        endpoint = _derive_edit_endpoint(self.endpoint or "")
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=True,
            event_hooks={"request": [self._check_request_cancellation]},
        ) as client:
            headers, auth = await self._request_headers(endpoint, approved_auth=approved_auth)
            request = client.build_request("POST", endpoint, data=data, files=files, headers=headers)
            log_image_generation_request(
                mode="image_to_image", endpoint=str(request.url), method=request.method,
                headers=request.headers, multipart_fields=data, files=file_log_entries,
                configured_model=self.model, timeout=timeout,
            )
            response = None
            try:
                response = await self._send_with_hosted_auth_retry(client, request, auth)
                self._log_response_meta("image_to_image", str(request.url), response)
                return await self._image_from_response(client, response)
            except Exception as exc:
                self._log_error_meta("image_to_image", str(request.url), response=response, exc=exc)
                raise


class ImageToolInitializer:
    """Adapt prepared tools independently of experience mode and learning."""

    def __init__(self, resources: SessionResources) -> None:
        self.resources = resources

    async def prepare(self) -> None:
        # Replace the list rather than mutating a caller-owned host tool catalog.
        self.resources.tools = [
            ModelRoutedImageTool(
                workspace_dir=str(tool.workspace_dir),
                output_dir=str(tool.output_dir),
                allow_full_access=tool.allow_full_access,
                permission_engine=tool._perm,
                endpoint=tool.endpoint,
                api_key=tool.api_key,
                model=tool.model,
                auth_file=tool.auth_file,
                timeout=tool.timeout,
                max_dimension=tool.max_dimension,
            ) if type(tool) is GenerateImageTool else tool
            for tool in self.resources.tools
        ]
