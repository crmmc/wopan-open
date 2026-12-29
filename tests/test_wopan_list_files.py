from __future__ import annotations

import base64
import json

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from openwopan.wopan.client import WopanClient
from openwopan.wopan.errors import (
    WopanAuthenticationError,
    WopanResponseError,
)
from openwopan.wopan.models import WopanItemKind

TOKEN = "1234567890abcdef-token"
COOKIE_HEADER = f"foo=bar; WoCloud-Web-Token={TOKEN}"


def _json_response(payload: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json=payload)


def _pkcs7_pad(data: bytes, block_size: int) -> bytes:
    padding = block_size - len(data) % block_size
    return data + bytes([padding]) * padding


def _pkcs7_unpad(data: bytes) -> bytes:
    padding = data[-1]
    return data[:-padding]


def _encrypt_wohome_payload(payload: dict[str, object]) -> str:
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    cipher = Cipher(algorithms.AES(TOKEN[:16].encode()), modes.CBC(b"wNSOYIB1k1DjY5lA"))
    encryptor = cipher.encryptor()
    encrypted = encryptor.update(_pkcs7_pad(encoded, 16)) + encryptor.finalize()
    return base64.b64encode(encrypted).decode("ascii")


def _decrypt_wohome_payload(payload: str) -> dict[str, object]:
    cipher = Cipher(algorithms.AES(TOKEN[:16].encode()), modes.CBC(b"wNSOYIB1k1DjY5lA"))
    decryptor = cipher.decryptor()
    decrypted = decryptor.update(base64.b64decode(payload)) + decryptor.finalize()
    decoded = json.loads(_pkcs7_unpad(decrypted).decode())
    assert isinstance(decoded, dict)
    return decoded


def test_list_files_maps_query_all_files_response_to_openwopan_items() -> None:
    captured_body: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_body
        captured_body = json.loads(request.content)
        assert request.url.path == "/wohome/dispatcher"
        assert request.headers["Accesstoken"] == TOKEN
        assert captured_body["header"]["key"] == "QueryAllFiles"
        assert captured_body["header"]["channel"] == "wohome"
        return _json_response(
            {
                "STATUS": "200",
                "MSG": "ok",
                "RSP": {
                    "RSP_CODE": "0000",
                    "RSP_DESC": "success",
                    "DATA": _encrypt_wohome_payload(
                        {
                            "systemDirs": [
                                {
                                    "id": "system-1",
                                    "name": "图片",
                                    "type": "0",
                                    "parentDirectoryId": "0",
                                    "size": 0,
                                    "createTime": "20260626010203",
                                }
                            ],
                            "files": [
                                {
                                    "id": "file-1",
                                    "fid": "fid-1",
                                    "name": "report.txt",
                                    "type": "1",
                                    "fileType": "4",
                                    "parentDirectoryId": "0",
                                    "size": "2048",
                                    "createTime": "20260626112233",
                                }
                            ],
                        }
                    ),
                },
            }
        )

    client = WopanClient(
        COOKIE_HEADER,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    items = client.list_files("0")

    param = _decrypt_wohome_payload(captured_body["body"]["param"])  # type: ignore[index]
    assert param["parentDirectoryId"] == "0"
    assert param["pageNum"] == 0
    assert param["pageSize"] == 100
    assert [item.name for item in items] == ["图片", "report.txt"]
    assert items[0].kind is WopanItemKind.FOLDER
    assert items[1].kind is WopanItemKind.FILE
    assert items[1].file_type == "4"
    assert items[1].download_id == "fid-1"
    assert items[1].size == 2048
    assert items[1].updated_at is not None
    assert items[1].updated_at.strftime("%Y-%m-%d %H:%M:%S") == "2026-06-26 11:22:33"


def test_list_files_maps_login_expired() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _json_response(
            {
                "STATUS": "200",
                "RSP": {
                    "RSP_CODE": "1001",
                    "RSP_DESC": "login expired",
                    "DATA": "",
                },
            }
        )

    client = WopanClient(
        COOKIE_HEADER,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(WopanAuthenticationError, match="login expired"):
        client.list_files("0")


def test_list_files_skips_items_with_unknown_type(caplog: pytest.LogCaptureFixture) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _json_response(
            {
                "STATUS": "200",
                "RSP": {
                    "RSP_CODE": "0000",
                    "RSP_DESC": "success",
                    "DATA": _encrypt_wohome_payload(
                        {
                            "files": [
                                {"id": "item-1", "name": "bad", "type": ""},
                                {"id": "item-2", "name": "report.txt", "type": "1"},
                                {"id": "item-3", "name": "unknown", "type": "9"},
                            ]
                        }
                    ),
                },
            }
        )

    client = WopanClient(
        COOKIE_HEADER,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with caplog.at_level("WARNING", logger="openwopan.wopan.client"):
        items = client.list_files("0")

    assert [item.item_id for item in items] == ["item-2"]
    assert "wopan.list_files.skip_item_unknown_type" in caplog.text
    assert "item-1" in caplog.text
    assert "item-3" in caplog.text

@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"id": "", "name": "missing-id", "type": "1"}, "missing id"),
        ({"id": "item-1", "name": "", "type": "1"}, "missing name"),
    ],
)
def test_list_files_rejects_items_missing_required_fields(
    payload: dict[str, object],
    message: str,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _json_response(
            {
                "STATUS": "200",
                "RSP": {
                    "RSP_CODE": "0000",
                    "RSP_DESC": "success",
                    "DATA": _encrypt_wohome_payload({"files": [payload]}),
                },
            }
        )

    client = WopanClient(
        COOKIE_HEADER,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(WopanResponseError, match=message):
        client.list_files("0")


def test_list_files_requires_parent_id() -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(500))
    client = WopanClient(
        COOKIE_HEADER,
        http_client=httpx.Client(transport=transport),
    )

    with pytest.raises(ValueError, match="parent_id"):
        client.list_files("")


def _file_item(item_id: str, *, name: str | None = None, item_type: str = "1") -> dict[str, object]:
    return {
        "id": item_id,
        "name": name or f"{item_id}.txt",
        "type": item_type,
        "parentDirectoryId": "0",
        "size": "1",
    }


def _paged_list_files_client(
    pages: dict[int, dict[str, object] | httpx.Response | Exception],
    requested_pages: list[int],
) -> WopanClient:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/wohome/dispatcher"
        body = json.loads(request.content)
        param = _decrypt_wohome_payload(body["body"]["param"])
        assert param["parentDirectoryId"] == "0"
        assert param["pageSize"] == 100
        page_num = param["pageNum"]
        assert isinstance(page_num, int)
        requested_pages.append(page_num)
        page = pages.get(page_num)
        if page is None:
            raise AssertionError(f"unexpected pageNum {page_num}")
        if isinstance(page, Exception):
            raise page
        if isinstance(page, httpx.Response):
            return page
        return _json_response(
            {
                "STATUS": "200",
                "MSG": "ok",
                "RSP": {
                    "RSP_CODE": "0000",
                    "RSP_DESC": "success",
                    "DATA": _encrypt_wohome_payload(page),
                },
            }
        )

    return WopanClient(
        COOKIE_HEADER,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def test_list_files_paginates_more_than_one_hundred_items_across_pages() -> None:
    requested_pages: list[int] = []
    client = _paged_list_files_client(
        {
            0: {"files": [_file_item(f"f{i:03d}") for i in range(100)]},
            1: {"files": [_file_item("f100")]},
        },
        requested_pages,
    )

    items = client.list_files("0")

    assert [item.item_id for item in items] == [f"f{i:03d}" for i in range(100)] + ["f100"]
    assert requested_pages == [0, 1]


def test_list_files_probes_next_page_after_exactly_one_hundred_items() -> None:
    requested_pages: list[int] = []
    client = _paged_list_files_client(
        {
            0: {"files": [_file_item(f"f{i:03d}") for i in range(100)]},
            1: {"files": []},
        },
        requested_pages,
    )

    items = client.list_files("0")

    assert [item.item_id for item in items] == [f"f{i:03d}" for i in range(100)]
    assert requested_pages == [0, 1]


@pytest.mark.parametrize("item_count", [0, 1, 99])
def test_list_files_short_page_issues_single_request(item_count: int) -> None:
    requested_pages: list[int] = []
    client = _paged_list_files_client(
        {0: {"files": [_file_item(f"f{i:03d}") for i in range(item_count)]}},
        requested_pages,
    )

    items = client.list_files("0")

    assert [item.item_id for item in items] == [f"f{i:03d}" for i in range(item_count)]
    assert requested_pages == [0]


def test_list_files_stops_when_full_page_repeats_previous_page() -> None:
    requested_pages: list[int] = []
    repeated_page: dict[str, object] = {"files": [_file_item(f"f{i:03d}") for i in range(100)]}
    client = _paged_list_files_client({0: repeated_page, 1: repeated_page}, requested_pages)

    items = client.list_files("0")

    assert [item.item_id for item in items] == [f"f{i:03d}" for i in range(100)]
    assert requested_pages == [0, 1]


def test_list_files_collects_short_final_page() -> None:
    requested_pages: list[int] = []
    client = _paged_list_files_client(
        {
            0: {"files": [_file_item(f"f{i:03d}") for i in range(100)]},
            1: {"files": [_file_item(f"f{i:03d}") for i in range(100, 150)]},
        },
        requested_pages,
    )

    items = client.list_files("0")

    assert [item.item_id for item in items] == [f"f{i:03d}" for i in range(150)]
    assert requested_pages == [0, 1]


def test_list_files_merges_system_dirs_and_dedupes_across_pages() -> None:
    requested_pages: list[int] = []
    system_dir = {"id": "system-1", "name": "图片", "type": "0", "parentDirectoryId": "0"}
    client = _paged_list_files_client(
        {
            0: {
                "systemDirs": [system_dir],
                "files": [_file_item(f"f{i:03d}") for i in range(99)],
            },
            1: {
                "systemDirs": [system_dir],
                "files": [_file_item("f099")],
            },
        },
        requested_pages,
    )

    items = client.list_files("0")

    assert [item.item_id for item in items] == ["system-1"] + [
        f"f{i:03d}" for i in range(100)
    ]
    assert requested_pages == [0, 1]


def test_list_files_counts_unknown_type_items_toward_page_size(
    caplog: pytest.LogCaptureFixture,
) -> None:
    requested_pages: list[int] = []
    client = _paged_list_files_client(
        {
            0: {
                "files": [_file_item(f"f{i:03d}") for i in range(99)]
                + [_file_item("unknown-1", name="weird", item_type="9")]
            },
            1: {"files": [_file_item("f099")]},
        },
        requested_pages,
    )

    with caplog.at_level("WARNING", logger="openwopan.wopan.client"):
        items = client.list_files("0")

    assert [item.item_id for item in items] == [f"f{i:03d}" for i in range(100)]
    assert requested_pages == [0, 1]
    assert "wopan.list_files.skip_item_unknown_type" in caplog.text
    assert "unknown-1" in caplog.text


@pytest.mark.parametrize(
    ("second_page", "expected_error"),
    [
        (
            _json_response(
                {
                    "STATUS": "200",
                    "RSP": {"RSP_CODE": "1001", "RSP_DESC": "login expired", "DATA": ""},
                }
            ),
            WopanAuthenticationError,
        ),
        ({"files": "oops"}, WopanResponseError),
        (httpx.ConnectError("offline"), httpx.HTTPError),
    ],
    ids=["login-expired", "malformed", "http-error"],
)
def test_list_files_propagates_second_page_failure(
    second_page: dict[str, object] | httpx.Response | Exception,
    expected_error: type[Exception],
) -> None:
    requested_pages: list[int] = []
    client = _paged_list_files_client(
        {
            0: {"files": [_file_item(f"f{i:03d}") for i in range(100)]},
            1: second_page,
        },
        requested_pages,
    )

    with pytest.raises(expected_error):
        client.list_files("0")
    assert requested_pages == [0, 1]


def test_client_requires_token_cookie_for_file_browser_session() -> None:
    with pytest.raises(WopanAuthenticationError, match="WoCloud-Web-Token"):
        WopanClient("foo=bar")
