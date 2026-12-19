from __future__ import annotations

import ast
import importlib.util
import struct
import sys
from pathlib import Path

import pytest

from widget import config as widget_config

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_prepare_build():
    script_path = REPO_ROOT / "packaging" / "windows" / "prepare_build.py"
    spec = importlib.util.spec_from_file_location("_pricing_prepare_build", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_pb = _load_prepare_build()
build_ico_bytes = _pb.build_ico_bytes
generate_app_icon = _pb.generate_app_icon
prepare_build = _pb.prepare_build
render_build_config_py = _pb.render_build_config_py
render_version_info_txt = _pb.render_version_info_txt
validate_server_url = _pb.validate_server_url
validate_version = _pb.validate_version


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://rates.example.com/", "https://rates.example.com"),
        ("https://rates.example.com/api/", "https://rates.example.com/api"),
        ("http://127.0.0.1:8000/", "http://127.0.0.1:8000"),
    ],
)
def test_validate_server_url_normalizes_valid_urls(raw: str, expected: str) -> None:
    assert validate_server_url(raw) == expected


@pytest.mark.parametrize(
    ("raw", "prod", "error_fragment"),
    [
        ("", False, "empty"),
        ("ftp://rates.example.com", False, "http:// or https://"),
        ("https://user:pass@rates.example.com", False, "credentials"),
        ("https://rates.example.com?a=1", False, "query"),
        ("https://rates.example.com#top", False, "query"),
        ("https://bad host.com", False, "whitespace"),
        ("http://rates.myshop.in", True, "https://"),
        ("https://127.0.0.1:8000", True, "placeholder or loopback"),
        ("https://localhost:8000", True, "placeholder or loopback"),
        ("https://rates.example.com", True, "placeholder or loopback"),
    ],
)
def test_validate_server_url_rejects_bad_inputs(
    raw: str,
    prod: bool,
    error_fragment: str,
) -> None:
    with pytest.raises(ValueError, match=error_fragment):
        validate_server_url(raw, require_prod_url=prod)


def test_validate_server_url_accepts_prod_https_domain() -> None:
    assert (
        validate_server_url("https://rates.copperco.in/", require_prod_url=True)
        == "https://rates.copperco.in"
    )


def test_validate_version_parsing_and_bounds() -> None:
    assert validate_version("0.2.3") == ("0.2.3", (0, 2, 3, 0))
    assert validate_version("v1.4.0") == ("1.4.0", (1, 4, 0, 0))
    assert validate_version("1.2.3.4") == ("1.2.3.4", (1, 2, 3, 4))

    for bad in ("latest", "1.2", "1.2.3-beta", "70000.0.0"):
        with pytest.raises(ValueError):
            validate_version(bad)


def test_render_build_config_and_version_info_are_valid_python() -> None:
    cfg_src = render_build_config_py("https://rates.copperco.in", "1.2.3")
    cfg_tree = ast.parse(cfg_src, filename="_build_config.py")
    values = {
        target.id: ast.literal_eval(node.value)
        for node in cfg_tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert values["BAKED_SERVER_URL"] == "https://rates.copperco.in"
    assert values["APP_VERSION"] == "1.2.3"

    ver_src = render_version_info_txt("1.2.3", (1, 2, 3, 0))
    tree = ast.parse(ver_src)
    assert isinstance(tree.body[0], ast.Expr)
    assert "filevers=(1, 2, 3, 0)" in ver_src
    assert "'1.2.3'" in ver_src

def test_build_ico_bytes_writes_valid_directory_and_256_zero_byte() -> None:
    fake_png_16 = b"\x89PNG\r\n\x1a\n16pxdata"
    fake_png_256 = b"\x89PNG\r\n\x1a\n256pxdata"
    ico = build_ico_bytes([(16, fake_png_16), (256, fake_png_256)])

    reserved, img_type, count = struct.unpack_from("<HHH", ico, 0)
    assert (reserved, img_type, count) == (0, 1, 2)

    w1, h1, _, _, planes1, bpp1, size1, off1 = struct.unpack_from("<BBBBHHII", ico, 6)
    w2, h2, _, _, planes2, bpp2, size2, off2 = struct.unpack_from("<BBBBHHII", ico, 22)

    assert (w1, h1, planes1, bpp1, size1, off1) == (16, 16, 1, 32, len(fake_png_16), 38)
    assert (w2, h2, planes2, bpp2, size2, off2) == (0, 0, 1, 32, len(fake_png_256), 38 + size1)
    assert ico[off1 : off1 + size1] == fake_png_16
    assert ico[off2 : off2 + size2] == fake_png_256

    with pytest.raises(ValueError, match="PNG"):
        build_ico_bytes([(16, b"not-a-png")])


def test_prepare_build_and_env_override_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_pkg = tmp_path / "widget"
    fake_pkg.mkdir()
    (fake_pkg / "__init__.py").write_text("", encoding="utf-8")

    cfg_file = fake_pkg / "_build_config.py"
    ver_file = tmp_path / "version_info.txt"
    url, ver = prepare_build(
        server_url="https://rates.copperco.in/",
        version="v2.0.1",
        require_prod_url=True,
        build_config_path=cfg_file,
        version_info_path=ver_file,
        skip_icon=True,
    )
    assert url == "https://rates.copperco.in"
    assert ver == "2.0.1"
    assert cfg_file.exists() and ver_file.exists()

    # Load generated _build_config temporarily in widget namespace to verify precedence
    spec_mod = importlib.util.spec_from_file_location("widget._build_config", cfg_file)
    assert spec_mod is not None and spec_mod.loader is not None
    fake_mod = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(fake_mod)
    monkeypatch.setitem(sys.modules, "widget._build_config", fake_mod)
    monkeypatch.delenv("PRICING_SERVER_URL", raising=False)

    loaded = widget_config.load_widget_config()
    assert loaded.server_url == "https://rates.copperco.in"
    assert widget_config.get_app_version() == "2.0.1"

    monkeypatch.setenv("PRICING_SERVER_URL", "http://127.0.0.1:9000/")
    assert widget_config.load_widget_config().server_url == "http://127.0.0.1:9000"


def test_pyinstaller_spec_and_installer_files_are_present_and_parseable() -> None:
    spec_path = REPO_ROOT / "packaging" / "windows" / "DailyPricingWidget.spec"
    iss_path = REPO_ROOT / "packaging" / "windows" / "installer.iss"
    wf_path = REPO_ROOT / ".github" / "workflows" / "ci-and-windows-build.yml"

    ast.parse(spec_path.read_text(encoding="utf-8"), filename=str(spec_path))
    iss_text = iss_path.read_text(encoding="utf-8")
    assert "PrivilegesRequired=lowest" in iss_text
    assert "DailyPricingWidget" in iss_text
    assert "Compression=lzma2" in iss_text
    assert wf_path.exists()


@pytest.mark.gui
def test_generate_app_icon_produces_valid_multi_size_ico(qapp, tmp_path: Path) -> None:
    assert qapp is not None
    out_ico = tmp_path / "app.ico"
    generate_app_icon(out_ico, sizes=(16, 32, 256))
    data = out_ico.read_bytes()
    reserved, img_type, count = struct.unpack_from("<HHH", data, 0)
    assert (reserved, img_type, count) == (0, 1, 3)
    assert len(data) > 500