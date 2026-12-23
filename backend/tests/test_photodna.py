from __future__ import annotations

import asyncio
import base64
import io
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from app.core.settings import Settings
from app.db.bot_models import AbuseReport
from app.db.models import Attachment
from app.media import jobs as media_jobs
from app.media import photodna as photodna_module
from app.media import photodna_sdk
from app.media.photodna import (
    PhotoDNAError,
    PhotoDNAFinding,
    PhotoDNAHash,
    PhotoDNAInputRejected,
    PhotoDNAMatchFlag,
    PhotoDNAUnavailable,
    image_ineligibility_reason,
    match_hashes,
    parse_generated_hashes,
    parse_match_response,
    photodna_report_values,
    scan_image,
    sdk_hash_generation_lock,
)
from app.media.photodna_dimensions import normalized_photodna_dimensions
from app.media.processing import content_digest


def settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "domain": "alpha.localhost",
        "environment": "test",
        "secret_key": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=",
        "database_url": "postgresql+asyncpg://kaede:kaede@postgres/kaede",
        "dragonfly_url": "redis://dragonfly:6379/0",
        "media_public_base_url": "https://media.alpha.localhost",
        "media_s3_access_key": "GK00000000000000000000000000000000",
        "media_s3_secret_key": "0" * 64,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def edge_hash() -> PhotoDNAHash:
    return PhotoDNAHash("PreHashV2", base64.b64encode(b"x" * 924).decode("ascii"))


def distinct_edge_hash(index: int) -> PhotoDNAHash:
    body = index.to_bytes(2, "big") + b"x" * 922
    return PhotoDNAHash("PreHashV2", base64.b64encode(body).decode("ascii"))


def test_edge_hash_requires_exact_sdk_v2_shape() -> None:
    assert len(edge_hash().value) == 1232
    with pytest.raises(PhotoDNAError, match="length"):
        PhotoDNAHash("PreHashV2", base64.b64encode(b"short").decode("ascii"))
    with pytest.raises(PhotoDNAError, match="non-base64"):
        PhotoDNAHash("PreHashV2", "!" * 1232)


def test_generated_animation_hash_collection_uses_the_full_safe_output_budget() -> None:
    rendered = json.dumps(
        {
            "DataRepresentation": "PreHashV2",
            "Values": [edge_hash().value for _ in range(900)],
        }
    ).encode()

    assert len(rendered) > 64 * 1024
    assert len(parse_generated_hashes(rendered)) == 900
    with pytest.raises(PhotoDNAError, match="oversized"):
        parse_generated_hashes(b" " * (photodna_module.MAX_GENERATOR_RESPONSE_BYTES + 1))


def test_match_response_preserves_only_bounded_incident_metadata() -> None:
    payload = {
        "TrackingId": "request-track",
        "MatchResults": [
            {
                "Status": {"Code": 3000, "Description": "OK", "Exception": None},
                "IsMatch": True,
                "TrackingId": "result-track",
                "MatchDetails": {
                    "MatchFlags": [
                        {
                            "Source": "Test",
                            "Violations": ["A1"],
                            "MatchDistance": 179,
                            "AdvancedInfo": [{"Key": "MatchId", "Value": "2600000"}],
                        }
                    ]
                },
            }
        ],
    }

    finding = parse_match_response(payload, 1)[0]

    assert finding == PhotoDNAFinding(
        tracking_id="result-track",
        flags=(
            PhotoDNAMatchFlag(
                source="Test",
                violations=("A1",),
                match_distance=179,
                match_id="2600000",
            ),
        ),
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"TrackingId": "track", "MatchResults": []},
        {
            "TrackingId": "track",
            "MatchResults": [
                {
                    "Status": {"Code": 3002},
                    "IsMatch": False,
                    "TrackingId": "track",
                }
            ],
        },
        {
            "TrackingId": "track",
            "MatchResults": [
                {
                    "Status": {"Code": 3000},
                    "IsMatch": "true",
                    "TrackingId": "track",
                }
            ],
        },
    ],
)
def test_match_response_fails_closed_on_ambiguous_results(payload: object) -> None:
    with pytest.raises(PhotoDNAError):
        parse_match_response(payload, 1)


@pytest.mark.parametrize("status", [3206, 3208], ids=["non-image", "size-ineligible"])
def test_documented_cloud_size_ineligibility_is_terminal(status: int) -> None:
    payload = {
        "TrackingId": "track",
        "MatchResults": [{"Status": {"Code": status}}],
    }

    with pytest.raises(PhotoDNAInputRejected, match="could not verify"):
        parse_match_response(payload, 1)


@pytest.mark.parametrize("status", [3206, 3208], ids=["non-image", "size-ineligible"])
def test_positive_match_wins_over_non_image_result_in_same_batch(status: int) -> None:
    payload = {
        "TrackingId": "request-track",
        "MatchResults": [
            {"Status": {"Code": status}},
            {
                "Status": {"Code": 3000},
                "IsMatch": True,
                "TrackingId": "matched-frame",
                "MatchDetails": {
                    "MatchFlags": [
                        {
                            "Source": "Test",
                            "Violations": ["A1"],
                            "MatchDistance": 1,
                        }
                    ]
                },
            },
        ],
    }

    findings = parse_match_response(payload, 2)

    assert findings[0] is None
    assert findings[1] is not None
    assert findings[1].tracking_id == "matched-frame"


async def test_match_client_pins_endpoint_headers_and_request_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json; charset=utf-8"},
            json={
                "TrackingId": "track",
                "MatchResults": [
                    {
                        "Status": {"Code": 3000, "Description": "OK"},
                        "IsMatch": False,
                        "TrackingId": "track",
                        "MatchDetails": None,
                    }
                ],
            },
            request=request,
        )

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=transport, **kwargs),
    )
    configured = settings(photodna_subscription_key="p" * 32)

    assert await match_hashes([edge_hash()], configured) == [None]
    assert len(requests) == 1
    request = requests[0]
    assert str(request.url) == (
        "https://api.microsoftmoderator.com/photodna/v1.0/MatchHash?enhance=false"
    )
    assert request.headers["Ocp-Apim-Subscription-Key"] == "p" * 32
    assert request.headers["Cache-Control"] == "no-cache"
    assert json.loads(request.content) == [
        {"DataRepresentation": "PreHashV2", "Value": edge_hash().value}
    ]


def test_settings_require_complete_enabled_photodna_configuration() -> None:
    with pytest.raises(ValidationError, match="photodna_subscription_key"):
        settings(photodna_enabled=True, photodna_sdk_root="/opt/photodna")
    with pytest.raises(ValidationError, match="PHOTODNA_EDGEHASHGENERATOR"):
        settings(photodna_enabled=True, photodna_subscription_key="p" * 32)
    with pytest.raises(ValidationError, match="must not be a placeholder"):
        settings(
            photodna_enabled=True,
            photodna_subscription_key="replace-with-real-key",
            photodna_sdk_root="/opt/photodna",
        )
    with pytest.raises(ValidationError, match="Microsoft PhotoDNA MatchHash"):
        settings(photodna_match_url="http://api.microsoftmoderator.com/photodna/v1.0/MatchHash")


def test_sdk_adapter_uses_microsoft_edge_v2_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    encoded = base64.b64encode(b"x" * 924)
    calls: list[tuple[int, int, int]] = []

    class Generator:
        def PhotoDnaEdgeHash(
            self,
            pixels: object,
            output: Any,
            width: int,
            height: int,
            stride: int,
            options: object,
        ) -> int:
            assert bytes(pixels) == bytes([0, 128, 128]) * (160 * 160)
            assert options == 0x90
            output.raw = encoded
            calls.append((width, height, stride))
            return 0

    edge = SimpleNamespace(
        PhotoDnaOptions=SimpleNamespace(
            Rgb=0,
            Rgba=0x100,
            Cmyk=0x300,
            HashFormatEdgeV2Base64=0x90,
        ),
        HashSize=SimpleNamespace(EdgeV2Base64=SimpleNamespace(value=1232)),
    )
    monkeypatch.setattr(photodna_sdk, "_sdk", lambda: (edge, Generator()))
    rendered = io.BytesIO()
    Image.new("RGB", (160, 160), "teal").save(rendered, format="PNG")

    assert photodna_sdk._hash(rendered.getvalue()) == encoded.decode("ascii")
    assert calls == [(160, 160, 0)]


@pytest.mark.parametrize(("image_format", "first_mode"), [("GIF", "RGB"), ("MPO", "L")])
def test_sdk_adapter_hashes_every_animation_frame(
    monkeypatch: pytest.MonkeyPatch, image_format: str, first_mode: str
) -> None:
    encoded = base64.b64encode(b"x" * 924)
    calls: list[tuple[int, int, int]] = []

    class Generator:
        def PhotoDnaEdgeHash(
            self,
            pixels: object,
            output: Any,
            width: int,
            height: int,
            stride: int,
            options: object,
        ) -> int:
            assert len(bytes(pixels)) == width * height * 3
            assert options == 0x90
            output.raw = encoded
            calls.append((width, height, stride))
            return 0

    edge = SimpleNamespace(
        PhotoDnaOptions=SimpleNamespace(
            Rgb=0,
            Rgba=0x100,
            Cmyk=0x300,
            HashFormatEdgeV2Base64=0x90,
        ),
        HashSize=SimpleNamespace(EdgeV2Base64=SimpleNamespace(value=1232)),
    )
    monkeypatch.setattr(photodna_sdk, "_sdk", lambda: (edge, Generator()))
    rendered = io.BytesIO()
    first = Image.new(first_mode, (160, 160), "teal")
    second = Image.new("RGB", (160, 160), "purple")
    first.save(rendered, format=image_format, save_all=True, append_images=[second], duration=100)

    assert photodna_sdk._hashes(rendered.getvalue()) == [
        encoded.decode("ascii"),
        encoded.decode("ascii"),
    ]
    assert calls == [(160, 160, 0), (160, 160, 0)]


def test_sdk_adapter_rejects_images_below_the_native_eligibility_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    edge = SimpleNamespace(PhotoDnaOptions=SimpleNamespace(Rgb=0))
    monkeypatch.setattr(photodna_sdk, "_sdk", lambda: (edge, object()))
    rendered = io.BytesIO()
    Image.new("RGB", (49, 160), "teal").save(rendered, format="PNG")

    with pytest.raises(photodna_sdk.PhotoDNASDKError, match="at least 50 pixels"):
        photodna_sdk._hash(rendered.getvalue())


def test_sdk_adapter_normalizes_small_icons_to_the_cloud_dimension_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    encoded = base64.b64encode(b"x" * 924)
    calls: list[tuple[int, int]] = []

    class Generator:
        def PhotoDnaEdgeHash(
            self,
            pixels: object,
            output: Any,
            width: int,
            height: int,
            stride: int,
            options: object,
        ) -> int:
            del pixels, stride, options
            output.raw = encoded
            calls.append((width, height))
            return 0

    edge = SimpleNamespace(
        PhotoDnaOptions=SimpleNamespace(
            Rgb=0,
            Rgba=0x100,
            Cmyk=0x300,
            HashFormatEdgeV2Base64=0x90,
        ),
        HashSize=SimpleNamespace(EdgeV2Base64=SimpleNamespace(value=1232)),
    )
    monkeypatch.setattr(photodna_sdk, "_sdk", lambda: (edge, Generator()))
    rendered = io.BytesIO()
    Image.new("RGB", (128, 128), "teal").save(rendered, format="JPEG")

    assert photodna_sdk._hash(rendered.getvalue()) == encoded.decode("ascii")
    assert calls == [(160, 160)]


def test_cloud_eligibility_allows_safe_small_icon_normalization() -> None:
    too_small = io.BytesIO()
    Image.new("RGB", (159, 160), "teal").save(too_small, format="PNG")
    large_source = io.BytesIO()
    Image.new("RGB", (1200, 1200), "teal").save(large_source, format="BMP")

    assert image_ineligibility_reason(too_small.getvalue()) is None
    assert len(large_source.getvalue()) > 4_000_000
    # MatchHash receives the fixed-size Edge Hash, not the source file. Do not
    # create an unscanned large-file bypass; Microsoft can return status 3208
    # if the generated hash is outside its current image eligibility window.
    assert image_ineligibility_reason(large_source.getvalue()) is None


def test_cloud_eligibility_terminally_rejects_pillow_decompression_bombs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def bomb(_stream: object) -> None:
        raise Image.DecompressionBombError("declared image dimensions exceed the decode limit")

    monkeypatch.setattr(photodna_module.Image, "open", bomb)

    with pytest.raises(PhotoDNAInputRejected, match="too large to scan safely"):
        image_ineligibility_reason(b"compressed image header")


def test_parent_and_isolated_adapter_downscale_large_static_image_for_hashing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_dimensions = (5001, 5000)
    expected_dimensions = (5000, 4999)
    encoded = base64.b64encode(b"x" * 924)
    resized: list[tuple[int, int]] = []
    hash_calls: list[tuple[int, int]] = []

    class Pixels:
        shape = (expected_dimensions[1], expected_dimensions[0], 3)

    class Rendered:
        mode = "RGB"
        info: dict[str, object] = {}

        def __init__(self, width: int, height: int) -> None:
            self.width = width
            self.height = height

        @property
        def size(self) -> tuple[int, int]:
            return self.width, self.height

        def convert(self, _mode: str) -> Rendered:
            return self

    class Source(Rendered):
        n_frames = 1

        def __enter__(self) -> Source:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def seek(self, _index: int) -> None:
            return None

        def draft(self, _mode: str, size: tuple[int, int]) -> None:
            assert size == expected_dimensions

        def resize(self, size: tuple[int, int], *_args: object, **_kwargs: object) -> Rendered:
            resized.append(size)
            return Rendered(*size)

    class Generator:
        def PhotoDnaEdgeHash(
            self,
            _pixels: object,
            output: Any,
            width: int,
            height: int,
            _stride: int,
            _options: object,
        ) -> int:
            hash_calls.append((width, height))
            output.raw = encoded
            return 0

    edge = SimpleNamespace(
        PhotoDnaOptions=SimpleNamespace(
            Rgb=0,
            Rgba=0x100,
            Cmyk=0x300,
            HashFormatEdgeV2Base64=0x90,
        ),
        HashSize=SimpleNamespace(EdgeV2Base64=SimpleNamespace(value=1232)),
    )
    monkeypatch.setattr(photodna_module.Image, "open", lambda _stream: Source(*source_dimensions))
    monkeypatch.setattr(photodna_sdk, "_sdk", lambda: (edge, Generator()))
    monkeypatch.setattr(photodna_sdk.np, "asarray", lambda _image: Pixels())
    monkeypatch.setattr(photodna_sdk.np, "ascontiguousarray", lambda pixels: pixels)

    assert normalized_photodna_dimensions(*source_dimensions) == expected_dimensions
    assert expected_dimensions[0] * expected_dimensions[1] <= 25_000_000
    assert image_ineligibility_reason(b"large static image") is None
    assert photodna_sdk._hash(b"large static image") == encoded.decode("ascii")
    assert resized == [expected_dimensions]
    assert hash_calls == [expected_dimensions]


def test_parent_and_isolated_adapter_reject_static_images_above_media_pixel_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Oversized:
        width = 10_001
        height = 10_000
        n_frames = 1
        size = (width, height)

        def __enter__(self) -> Oversized:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(photodna_module.Image, "open", lambda _stream: Oversized())

    with pytest.raises(PhotoDNAInputRejected, match="too large to scan safely"):
        image_ineligibility_reason(b"oversized static image")

    monkeypatch.setattr(photodna_sdk, "_sdk", lambda: (object(), object()))
    with pytest.raises(photodna_sdk.PhotoDNASDKError, match="image pixel limit exceeded"):
        photodna_sdk._hashes(b"oversized static image")


def test_large_static_normalization_does_not_relax_animation_pixel_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class OversizedAnimation:
        width = 4_000
        height = 4_000
        n_frames = 2
        size = (width, height)

        def __enter__(self) -> OversizedAnimation:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(photodna_module.Image, "open", lambda _stream: OversizedAnimation())

    with pytest.raises(PhotoDNAInputRejected, match="animated image is too large"):
        image_ineligibility_reason(b"oversized animation")

    monkeypatch.setattr(photodna_sdk, "_sdk", lambda: (object(), object()))
    with pytest.raises(photodna_sdk.PhotoDNASDKError, match="animation pixel limit exceeded"):
        photodna_sdk._hashes(b"oversized animation")


async def test_sdk_directory_lock_serializes_independent_process_admission(tmp_path: Any) -> None:
    import sys
    import textwrap

    child = None
    script = textwrap.dedent("""
        import asyncio, sys
        from app.media import photodna
        flock = photodna.fcntl.flock
        reported = False
        def observed_flock(*args):
            global reported
            try:
                return flock(*args)
            except BlockingIOError:
                if not reported:
                    print('blocked', flush=True)
                    reported = True
                raise
        photodna.fcntl.flock = observed_flock
        async def run():
            async with photodna.sdk_hash_generation_lock(sys.argv[1]):
                print('acquired', flush=True)
        asyncio.run(run())
    """)
    try:
        async with asyncio.timeout(10):
            async with sdk_hash_generation_lock(str(tmp_path)):
                child = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-c",
                    script,
                    str(tmp_path),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                assert child.stdout is not None
                assert await child.stdout.readline() == b"blocked\n"
            assert await child.stdout.readline() == b"acquired\n"
            stdout, stderr = await child.communicate()
            assert child.returncode == 0, stderr.decode()
            assert stdout == b""
    finally:
        if child is not None and child.returncode is None:
            child.kill()
            await child.wait()


async def test_cancelled_hash_generation_kills_and_reaps_decoder_child(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    started = asyncio.Event()

    class Process:
        returncode: int | None = None
        killed = False
        waited = False

        async def communicate(self, _data: bytes) -> tuple[bytes, bytes]:
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def wait(self) -> int:
            self.waited = True
            return self.returncode or 0

    process = Process()

    async def spawn(*_args: object, **_kwargs: object) -> Process:
        return process

    monkeypatch.setattr(photodna_module.asyncio, "create_subprocess_exec", spawn)
    configured = settings(photodna_sdk_root=str(tmp_path))
    task = asyncio.create_task(photodna_module.generate_edge_hashes(b"image", configured))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert process.killed is True
    assert process.waited is True


async def test_hash_generator_spawn_failure_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    async def spawn(*_args: object, **_kwargs: object) -> None:
        raise OSError("process table unavailable")

    monkeypatch.setattr(photodna_module.asyncio, "create_subprocess_exec", spawn)
    configured = settings(photodna_sdk_root=str(tmp_path))

    with pytest.raises(PhotoDNAUnavailable, match="generation is unavailable"):
        await photodna_module.generate_edge_hashes(b"image", configured)


async def test_scan_image_matches_all_frames_in_bounded_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hashes = [distinct_edge_hash(index) for index in range(7)]
    finding = PhotoDNAFinding(
        tracking_id="tracking",
        flags=(PhotoDNAMatchFlag("Test", ("A1",), 0, "match"),),
    )
    batch_sizes: list[int] = []
    submitted: list[PhotoDNAHash] = []

    async def generate(_data: bytes, _settings: Settings) -> list[PhotoDNAHash]:
        return hashes

    clients: list[httpx.AsyncClient] = []

    async def match(
        batch: list[PhotoDNAHash],
        _settings: Settings,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> list[PhotoDNAFinding | None]:
        batch_sizes.append(len(batch))
        submitted.extend(batch)
        assert client is not None
        clients.append(client)
        return [None] * (len(batch) - 1) + ([finding] if len(batch_sizes) == 2 else [None])

    monkeypatch.setattr(photodna_module, "generate_edge_hashes", generate)
    monkeypatch.setattr(photodna_module, "match_hashes", match)
    rendered = io.BytesIO()
    Image.new("RGB", (160, 160), "teal").save(rendered, format="PNG")
    configured = settings(
        photodna_enabled=True,
        photodna_subscription_key="p" * 32,
        photodna_sdk_root="/opt/photodna",
    )

    assert await scan_image(rendered.getvalue(), configured) == finding
    assert batch_sizes == [5, 2]
    assert clients[0] is clients[1]

    assert submitted == hashes


async def test_scan_image_deduplicates_hashes_and_bounds_batch_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hashes = [distinct_edge_hash(index) for index in range(25)] + [distinct_edge_hash(0)] * 5
    release = asyncio.Event()
    active = 0
    peak = 0
    batch_sizes: list[int] = []

    async def generate(_data: bytes, _settings: Settings) -> list[PhotoDNAHash]:
        return hashes

    async def match(
        batch: list[PhotoDNAHash],
        _settings: Settings,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> list[PhotoDNAFinding | None]:
        nonlocal active, peak
        assert client is not None
        active += 1
        peak = max(peak, active)
        batch_sizes.append(len(batch))
        asyncio.get_running_loop().call_soon(release.set)
        await release.wait()
        active -= 1
        return [None] * len(batch)

    monkeypatch.setattr(photodna_module, "generate_edge_hashes", generate)
    monkeypatch.setattr(photodna_module, "match_hashes", match)
    rendered = io.BytesIO()
    Image.new("RGB", (160, 160), "teal").save(rendered, format="PNG")
    configured = settings(
        photodna_enabled=True,
        photodna_subscription_key="p" * 32,
        photodna_sdk_root="/opt/photodna",
    )

    assert await scan_image(rendered.getvalue(), configured) is None
    assert batch_sizes == [5, 5, 5, 5, 5]
    assert 0 < peak <= photodna_module.MAX_CONCURRENT_MATCH_BATCHES


async def test_later_batch_match_wins_over_earlier_non_image_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hashes = [distinct_edge_hash(index) for index in range(7)]
    finding = PhotoDNAFinding(
        tracking_id="matched-later-frame",
        flags=(PhotoDNAMatchFlag("Test", ("A1",), 0, "match"),),
    )
    batch_sizes: list[int] = []

    async def generate(_data: bytes, _settings: Settings) -> list[PhotoDNAHash]:
        return hashes

    async def match(
        batch: list[PhotoDNAHash],
        _settings: Settings,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> list[PhotoDNAFinding | None]:
        assert client is not None
        batch_sizes.append(len(batch))
        if len(batch_sizes) == 1:
            raise PhotoDNAInputRejected("one frame was not verifiable")
        return [finding, None]

    monkeypatch.setattr(photodna_module, "generate_edge_hashes", generate)
    monkeypatch.setattr(photodna_module, "match_hashes", match)
    rendered = io.BytesIO()
    Image.new("RGB", (160, 160), "teal").save(rendered, format="PNG")
    configured = settings(
        photodna_enabled=True,
        photodna_subscription_key="p" * 32,
        photodna_sdk_root="/opt/photodna",
    )

    assert await scan_image(rendered.getvalue(), configured) == finding
    assert batch_sizes == [5, 2]


def test_automated_report_never_retains_image_or_photodna_hash() -> None:
    finding = PhotoDNAFinding(
        tracking_id="tracking",
        flags=(PhotoDNAMatchFlag("NCMEC", ("A1",), 0, "match"),),
    )

    values = photodna_report_values(
        report_id=7,
        attachment_ref="7@alpha.localhost",
        finding=finding,
        uploader_ref="3@alpha.localhost",
        detected_content_type="image/png",
        content_sha256="a" * 64,
    )

    evidence = cast(dict[str, Any], values["evidence"])
    assert values["source"] == "photodna"
    assert values["reporter_id"] is None
    assert values["target_type"] == "attachment"
    assert evidence["bytes_retained"] is False
    assert evidence["photodna_hash_retained"] is False
    assert evidence == {
        "provider": "microsoft_photodna",
        "provider_tracking_id": "tracking",
        "attachment_ref": "7@alpha.localhost",
        "detected_content_type": "image/png",
        "content_sha256": "a" * 64,
        "match_flags": [
            {"source": "NCMEC", "violations": ["A1"], "match_distance": 0, "match_id": "match"}
        ],
        "bytes_retained": False,
        "photodna_hash_retained": False,
        "uploader_ref": "3@alpha.localhost",
    }


@pytest.mark.parametrize("preservation_fails", [False, True])
async def test_local_match_preserves_exact_bytes_before_deleting_scanned_source(
    monkeypatch: pytest.MonkeyPatch,
    preservation_fails: bool,
) -> None:
    from app.safety import service as safety_service

    image = io.BytesIO()
    Image.new("RGB", (160, 160), "teal").save(image, format="PNG")
    body = image.getvalue()
    attachment = Attachment(
        id=77,
        origin_domain="alpha.localhost",
        uploader_id=3,
        uploader_domain="alpha.localhost",
        filename="photo.png",
        content_type="image/png",
        size=len(body),
        object_key="alpha.localhost/77/staging/original",
        staging_object_key="alpha.localhost/77/staging/original",
        scan_status="pending",
        encryption_mode="plaintext",
        purpose="attachment",
        upload_expires_at=datetime.now(UTC) + timedelta(minutes=10),
        finalized_at=datetime.now(UTC),
        variants={},
    )
    finding = PhotoDNAFinding(
        tracking_id="tracking",
        flags=(PhotoDNAMatchFlag("Test", ("A1",), 10, "match"),),
    )
    events: list[str] = []
    deleted_keys: set[str] = set()

    class Session:
        def __init__(self) -> None:
            self.scalar_calls = 0
            self.added: list[object] = []

        async def scalar(self, _statement: object) -> object | None:
            self.scalar_calls += 1
            # The lifecycle now acquires the per-media advisory fence before
            # selecting the Attachment row.
            return attachment if self.scalar_calls == 2 else None

        async def get(self, model: object, _key: object) -> object | None:
            return None

        async def refresh(self, _attachment: object, **_kwargs: object) -> None:
            pass

        def add(self, value: object) -> None:
            self.added.append(value)

        async def commit(self) -> None:
            events.append("commit")

        async def rollback(self) -> None:
            events.append("rollback")

    session = Session()

    class Storage:
        def __init__(self, _settings: object) -> None:
            pass

        async def get(self, *_args: object, **_kwargs: object) -> bytes:
            return body

        async def delete(self, _bucket: str, key: str) -> None:
            assert key in {attachment.object_key, attachment.staging_object_key}
            deleted_keys.add(key)
            events.append("delete")

        async def put(self, *_args: object, **_kwargs: object) -> None:
            assert _args[1].startswith("scanning/")
            assert _args[2] == body
            events.append("seal")

    monkeypatch.setattr(media_jobs, "S3Storage", Storage)

    async def clean_scan(*_args: object) -> str:
        return "clean"

    async def match(*_args: object, **_kwargs: object) -> PhotoDNAFinding:
        return finding

    monkeypatch.setattr(media_jobs, "clamav_scan", clean_scan)
    monkeypatch.setattr(media_jobs, "scan_image", match)
    monkeypatch.setattr(media_jobs, "try_lock_asset_digest", AsyncMock(return_value=True))

    async def preserve(_session, _settings, _report, _attachment, data, _finding, **_kwargs):
        assert data == body
        assert _attachment.object_key.startswith("scanning/")
        events.append("preserve")
        if preservation_fails:
            raise ValueError("invalid evidence encryption key")
        return SimpleNamespace(id=77)

    monkeypatch.setattr(safety_service, "capture_finding", preserve)
    config = settings(
        photodna_enabled=True,
        photodna_subscription_key="p" * 32,
        photodna_sdk_root="/opt/photodna",
    )
    if preservation_fails:
        with pytest.raises(media_jobs.TerminalCommitPreparationError):
            await media_jobs.process_attachment_record(
                cast(Any, session), config, attachment.id, attachment.origin_domain
            )
        assert events == ["seal", "commit", "preserve", "rollback"]
        assert attachment.deleted_at is None
        return

    result = await media_jobs.process_attachment_record(
        cast(Any, session), config, attachment.id, attachment.origin_domain
    )

    assert result == "pending_review"
    assert attachment.scan_status == "pending"
    assert attachment.deleted_at is None
    assert events == ["seal", "commit", "preserve", "commit", "delete", "delete"]
    assert deleted_keys == {attachment.object_key, attachment.staging_object_key}
    assert attachment.staging_object_key == "alpha.localhost/77/staging/original"
    assert len(session.added) == 1
    report = cast(AbuseReport, session.added[0])
    assert report.source == "photodna"
    assert report.evidence["bytes_retained"] is False


async def test_photodna_input_rejection_is_terminal_without_match_report_or_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image = io.BytesIO()
    Image.new("RGB", (160, 160), "teal").save(image, format="PNG")
    body = image.getvalue()
    attachment = Attachment(
        id=78,
        origin_domain="alpha.localhost",
        uploader_id=3,
        uploader_domain="alpha.localhost",
        filename="oversized.png",
        content_type="image/png",
        size=len(body),
        object_key="alpha.localhost/78/staging/original",
        staging_object_key="alpha.localhost/78/staging/original",
        scan_status="pending",
        encryption_mode="plaintext",
        purpose="attachment",
        upload_expires_at=datetime.now(UTC) + timedelta(minutes=10),
        finalized_at=datetime.now(UTC),
        variants={},
    )
    events: list[str] = []

    class Session:
        def __init__(self) -> None:
            self.scalar_calls = 0

        async def scalar(self, _statement: object) -> object | None:
            self.scalar_calls += 1
            return attachment if self.scalar_calls == 2 else None

        async def commit(self) -> None:
            events.append("commit")

        async def rollback(self) -> None:
            raise AssertionError("terminal policy rejection must not roll back for retry")

        async def get(self, *_args: object) -> object | None:
            raise AssertionError("policy rejection must not query or create a PhotoDNA report")

        def add(self, _value: object) -> None:
            raise AssertionError("policy rejection must not create a PhotoDNA report")

    class Storage:
        def __init__(self, _settings: object) -> None:
            pass

        async def get(self, *_args: object, **_kwargs: object) -> bytes:
            return body

        async def delete(self, _bucket: str, key: str) -> None:
            assert key == attachment.object_key
            events.append("delete")

        async def put(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError("policy-rejected bytes must never be promoted")

    async def clean_scan(*_args: object) -> str:
        return "clean"

    async def reject(*_args: object, **_kwargs: object) -> None:
        raise PhotoDNAInputRejected("image is too large to scan safely")

    monkeypatch.setattr(media_jobs, "S3Storage", Storage)
    monkeypatch.setattr(media_jobs, "clamav_scan", clean_scan)
    monkeypatch.setattr(media_jobs, "scan_image", reject)
    monkeypatch.setattr(media_jobs, "try_lock_asset_digest", AsyncMock(return_value=True))

    result = await media_jobs.process_attachment_record(
        cast(Any, Session()), settings(), attachment.id, attachment.origin_domain
    )

    assert result == "rejected"
    assert attachment.scan_status == "rejected"
    assert attachment.deleted_at is not None
    assert events == ["commit", "delete"]


async def test_clean_public_asset_transition_propagates_retained_terminal_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image = io.BytesIO()
    Image.new("RGB", (160, 160), "teal").save(image, format="PNG")
    body = image.getvalue()
    attachment = Attachment(
        id=80,
        origin_domain="alpha.localhost",
        uploader_id=3,
        uploader_domain="alpha.localhost",
        filename="avatar.png",
        content_type="image/png",
        size=len(body),
        object_key="alpha.localhost/80/staging/original",
        staging_object_key="alpha.localhost/80/staging/original",
        scan_status="pending",
        encryption_mode="plaintext",
        purpose="avatar",
        upload_expires_at=datetime.now(UTC) + timedelta(minutes=10),
        finalized_at=datetime.now(UTC),
        variants={},
    )
    scalar_values = iter((None, attachment, None, 77))
    commits: list[str] = []

    class Session:
        async def scalar(self, _statement: object) -> object | None:
            return next(scalar_values)

        async def commit(self) -> None:
            commits.append("commit")

    put = AsyncMock()

    class Storage:
        def __init__(self, _settings: object) -> None:
            pass

        async def get(self, *_args: object, **_kwargs: object) -> bytes:
            return body

        async def put(self, *args: object, **kwargs: object) -> None:
            await put(*args, **kwargs)

    async def discard(_session: object, _settings: object, item: Attachment) -> None:
        item.deleted_at = datetime.now(UTC)

    digest_try_lock = AsyncMock(return_value=True)
    before_terminal = AsyncMock()
    delete_objects = AsyncMock(return_value=True)
    monkeypatch.setattr(media_jobs, "S3Storage", Storage)
    monkeypatch.setattr(media_jobs, "clamav_scan", AsyncMock(return_value="clean"))
    monkeypatch.setattr(media_jobs, "scan_image", AsyncMock(return_value=None))
    monkeypatch.setattr(media_jobs, "discard_attachment", discard)
    monkeypatch.setattr(media_jobs, "try_lock_asset_digest", digest_try_lock)
    monkeypatch.setattr(media_jobs, "delete_terminal_attachment_objects", delete_objects)

    result = await media_jobs.process_attachment_record(
        cast(Any, Session()),
        settings(),
        attachment.id,
        attachment.origin_domain,
        before_terminal_commit=before_terminal,
    )

    assert result == "rejected"
    assert attachment.scan_status == "rejected"
    assert attachment.deleted_at is not None
    assert commits == ["commit"]
    # One acquisition gates clean publication; the reentrant acquisition is
    # the ordinary terminal-commit preparation before its signed source work.
    assert digest_try_lock.await_count == 2
    before_terminal.assert_awaited_once_with(attachment)
    put.assert_not_awaited()
    delete_objects.assert_awaited_once()


async def test_legacy_reprocessing_persists_photodna_policy_rejection_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image = io.BytesIO()
    Image.new("RGB", (160, 160), "teal").save(image, format="GIF")
    body = image.getvalue()
    variant_keys = {
        name: {"object_key": f"alpha.localhost/79/{name}.webp"}
        for name in ("thumbnail_128", "thumbnail_512", "thumbnail_1024")
    }
    attachment = Attachment(
        id=79,
        origin_domain="alpha.localhost",
        uploader_id=3,
        uploader_domain="alpha.localhost",
        filename="legacy.gif",
        content_type="image/gif",
        detected_content_type="image/gif",
        content_sha256=content_digest(body),
        size=len(body),
        object_key="alpha.localhost/79/clean/original",
        staging_object_key=None,
        scan_status="clean",
        encryption_mode="plaintext",
        purpose="attachment",
        upload_expires_at=datetime.now(UTC) - timedelta(days=1),
        finalized_at=datetime.now(UTC) - timedelta(days=1),
        variants=variant_keys,
    )
    deleted: set[tuple[str, str]] = set()

    class Session:
        def __init__(self) -> None:
            self.scalar_calls = 0
            self.commits = 0

        async def scalar(self, _statement: object) -> object | None:
            self.scalar_calls += 1
            return attachment if self.scalar_calls == 2 else None

        async def commit(self) -> None:
            self.commits += 1

        async def rollback(self) -> None:
            raise AssertionError("deterministic policy rejection must not be retried")

        async def get(self, *_args: object) -> object | None:
            raise AssertionError("policy rejection must not create a PhotoDNA report")

        def add(self, _value: object) -> None:
            raise AssertionError("policy rejection must not create a PhotoDNA report")

    session = Session()

    class Storage:
        def __init__(self, _settings: object) -> None:
            pass

        async def get(self, *_args: object, **_kwargs: object) -> bytes:
            return body

        async def delete(self, bucket: str, key: str) -> None:
            deleted.add((bucket, key))

        async def put(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError("policy-rejected legacy bytes must never be promoted")

    async def reject(*_args: object, **_kwargs: object) -> None:
        raise PhotoDNAInputRejected("animated image has too many frames to scan safely")

    monkeypatch.setattr(media_jobs, "S3Storage", Storage)
    monkeypatch.setattr(media_jobs, "scan_image", reject)
    monkeypatch.setattr(media_jobs, "try_lock_asset_digest", AsyncMock(return_value=True))

    result = await media_jobs.process_attachment_record(
        cast(Any, session), settings(), attachment.id, attachment.origin_domain
    )

    assert result == "rejected"
    assert attachment.scan_status == "rejected"
    assert attachment.deleted_at is not None
    assert attachment.staging_object_key == attachment.object_key
    assert session.commits == 1
    assert deleted == {
        ("kaede-attachments", attachment.object_key),
        *(("kaede-derived", item["object_key"]) for item in variant_keys.values()),
    }


def test_sdk_adapter_deduplicates_identical_frames_and_downscales_animations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    encoded = base64.b64encode(b"y" * 924)
    calls: list[tuple[int, int]] = []

    class Generator:
        def PhotoDnaEdgeHash(
            self,
            pixels: object,
            output: Any,
            width: int,
            height: int,
            _stride: int,
            _options: object,
        ) -> int:
            calls.append((width, height))
            output.raw = encoded
            return 0

    edge = SimpleNamespace(
        PhotoDnaOptions=SimpleNamespace(
            Rgb=0,
            Rgba=0x100,
            Cmyk=0x300,
            HashFormatEdgeV2Base64=0x90,
        ),
        HashSize=SimpleNamespace(EdgeV2Base64=SimpleNamespace(value=1232)),
    )
    monkeypatch.setattr(photodna_sdk, "_sdk", lambda: (edge, Generator()))
    rendered = io.BytesIO()
    frames = [
        Image.new("RGB", (800, 600), "teal"),
        Image.new("RGB", (800, 600), "purple"),
        Image.new("RGB", (800, 600), "teal"),
    ]
    frames[0].save(
        rendered,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=100,
    )

    with Image.open(io.BytesIO(rendered.getvalue())) as saved:
        assert getattr(saved, "n_frames", 1) == 3

    hashes = photodna_sdk._hashes(rendered.getvalue())
    # Duplicate third frame is skipped before invoking the native SDK, and
    # 800x600 animation frames are downscaled to <= 512 px on the long edge.
    assert len(hashes) == 2
    assert calls == [(512, 384), (512, 384)]


def test_photodna_enforces_30_second_animation_ceiling_and_two_lane_classification() -> None:
    short_gif = io.BytesIO()
    frames = [Image.new("RGB", (160, 160), "teal"), Image.new("RGB", (160, 160), "purple")]
    frames[0].save(
        short_gif,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[100, 100],
    )
    inspection = photodna_module.inspect_image_for_photodna(short_gif.getvalue())
    assert inspection.lane == "fast"
    assert inspection.frames == 2
    assert inspection.duration_ms == 200

    too_long_gif = io.BytesIO()
    long_frames = [Image.new("RGB", (160, 160), (i * 50, 100, 100)) for i in range(4)]
    long_frames[0].save(
        too_long_gif,
        format="GIF",
        save_all=True,
        append_images=long_frames[1:],
        duration=[10_000, 10_000, 10_000, 1_000],
    )
    with pytest.raises(PhotoDNAInputRejected, match="30-second limit"):
        photodna_module.inspect_image_for_photodna(too_long_gif.getvalue())


async def test_scan_image_decodes_animation_once_and_stops_matching_after_first_positive_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rendered = io.BytesIO()
    frames = [Image.new("RGB", (160, 160), (i % 256, 40, 80)) for i in range(70)]
    frames[0].save(
        rendered,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=50,
    )
    hashes = [distinct_edge_hash(i) for i in range(70)]
    generate = AsyncMock(return_value=hashes)
    match = AsyncMock(return_value=[photodna_module.PhotoDNAFinding(tracking_id="trk-1", flags=())])
    monkeypatch.setattr(photodna_module, "generate_edge_hashes", generate)
    monkeypatch.setattr(photodna_module, "match_hashes", match)
    configured = settings(
        photodna_enabled=True,
        photodna_subscription_key="p" * 32,
        photodna_sdk_root="/opt/photodna",
    )

    with pytest.raises(photodna_module.PhotoDNAAnimationDeferred):
        await photodna_module.scan_image(
            rendered.getvalue(), configured, allow_slow_animation=False
        )
    generate.assert_not_awaited()
    finding = await photodna_module.scan_image(rendered.getvalue(), configured)
    assert finding is not None
    assert finding.tracking_id == "trk-1"
    generate.assert_awaited_once_with(rendered.getvalue(), configured, lane="animation", redis=None)
    assert [item for call in match.await_args_list for item in call.args[0]] == hashes[:64]


async def test_photo_admission_skips_frame_decoding_and_rejects_bad_worker_input(monkeypatch):
    image = io.BytesIO()
    first = Image.new("RGB", (160, 160), "red")
    first.save(
        image, format="WEBP", save_all=True, append_images=[Image.new("RGB", first.size, "blue")]
    )
    monkeypatch.setattr(
        photodna_module, "load_frame_timing", lambda _: pytest.fail("decoded during admission")
    )
    assert (await photodna_module.inspect_scan_header(image.getvalue())).frames == 2
    process = SimpleNamespace(
        returncode=photodna_sdk.INVALID_IMAGE_EXIT_CODE,
        communicate=AsyncMock(return_value=(b"", b"")),
    )
    monkeypatch.setattr(
        photodna_module.asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )
    with pytest.raises(PhotoDNAInputRejected):
        await photodna_module.generate_edge_hashes(
            image.getvalue(), settings(photodna_sdk_root="/test")
        )


@pytest.mark.asyncio
async def test_dedicated_scanner_authenticates_and_fails_closed(monkeypatch):
    from app.media import scanner

    token = "x" * 48
    config = settings(
        photodna_enabled=True,
        photodna_scanner_url="http://photodna:8310",
        photodna_scanner_token=token,
    )
    with pytest.raises(ValueError, match="dedicated scanning callers"):
        settings(
            photodna_enabled=True,
            photodna_scanner_url="http://photodna:8310",
            photodna_scanner_token=token,
            photodna_subscription_key="p" * 32,
        )

    provider = scanner.ScannerSettings(
        _env_file=None,
        photodna_enabled=True,
        photodna_scanner_token=token,
        photodna_subscription_key="p" * 32,
        photodna_sdk_root="/opt/photodna",
        dragonfly_url="redis://localhost:6379/0",
        media_max_attachment_bytes=8,
    )
    redis = object()
    monkeypatch.setattr(scanner.app.state, "settings", provider, raising=False)
    monkeypatch.setattr(scanner.app.state, "redis", redis, raising=False)
    monkeypatch.setattr(scanner.app.state, "slots", asyncio.Semaphore(1), raising=False)
    finding = PhotoDNAFinding("tracking", (PhotoDNAMatchFlag("source", ("code",), 1, None),))
    check = AsyncMock(
        side_effect=[
            None,
            finding,
            PhotoDNAUnavailable("offline"),
            PhotoDNAInputRejected("bad input"),
        ]
    )
    monkeypatch.setattr(scanner, "scan_image", check)
    original = httpx.AsyncClient
    transport = httpx.ASGITransport(app=scanner.app)
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: original(transport=transport, **kwargs)
    )
    async with original(transport=transport, base_url="http://photodna:8310") as client:
        assert (await client.post("/scan", content=b"img")).status_code == 401
    with pytest.raises(PhotoDNAUnavailable):
        await scan_image(b"x" * 9, config)
    check.assert_not_awaited()
    assert await scan_image(b"img", config, user_key="one:2") is None
    check.assert_awaited_once_with(
        b"img", provider, redis=redis, user_key="one:2", allow_slow_animation=True
    )
    assert await scan_image(b"img", config) == finding
    with pytest.raises(PhotoDNAUnavailable):
        await scan_image(b"img", config)
    with pytest.raises(PhotoDNAInputRejected):
        await scan_image(b"img", config)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"status": "clean", "digest": "stale"})
    )
    with pytest.raises(PhotoDNAUnavailable):
        await scan_image(b"img", config)


def test_render_input_never_accepts_a_writable_key_or_changed_digest():
    digest = "a" * 64
    attachment = Attachment(
        id=80,
        origin_domain="alpha.localhost",
        scan_status="pending",
        encryption_mode="plaintext",
        purpose="sticker",
        media_transform={"remove_background": True},
        content_sha256=digest,
        detected_content_type="image/png",
        staging_object_key="alpha.localhost/80/staging/original",
        object_key="alpha.localhost/80/staging/original",
    )
    assert not media_jobs.RenderInput(attachment.object_key, digest, True).matches(attachment)
    attachment.object_key = f"scanned/alpha.localhost/80/{digest}"
    stage = media_jobs.RenderInput(attachment.object_key, digest, True)
    assert stage.matches(attachment)
    assert not media_jobs.RenderInput(attachment.object_key, digest, False).matches(attachment)
    attachment.content_sha256 = "b" * 64
    assert not stage.matches(attachment)
