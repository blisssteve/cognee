from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_dockerfile_static_assertions():
    dockerfile_path = REPO_ROOT / "Dockerfile"
    assert dockerfile_path.exists(), "Dockerfile must exist"
    content = dockerfile_path.read_text()

    # 1. COPY sources exist
    copy_lines = [
        line.strip()
        for line in content.splitlines()
        if line.strip().startswith("COPY") and not line.strip().startswith("COPY --from=")
    ]
    for line in copy_lines:
        parts = line.split()
        src = parts[1]
        src_path = REPO_ROOT / src.lstrip("./")
        assert src_path.exists(), f"COPY source {src} ({src_path}) must exist in repo"

    # Specific critical copy sources
    assert (REPO_ROOT / "patches" / "cognee_community_hybrid_adapter_falkor-0.4.0-py3-none-any.whl").exists()
    assert (REPO_ROOT / "patches" / "patch_adapter.py").exists()

    # 2. nonroot architecture
    assert "useradd --uid 1000 --gid 1000" in content or "useradd" in content
    assert "USER cognee" in content
    assert "/cognee-storage" in content

    # 3. instructor extras present in both uv sync steps
    sync_matches = re.findall(r"uv sync[^\n]+", content)
    assert len(sync_matches) >= 2, f"Expected at least 2 uv sync commands, found {len(sync_matches)}"
    for idx, sync_cmd in enumerate(sync_matches):
        assert "--extra instructor" in sync_cmd, f"uv sync #{idx + 1} missing '--extra instructor': {sync_cmd}"

    # 4. adapter pin + patch in order:
    # wheel copy -> pip install -> patch copy -> patch run
    pos_wheel_copy = content.find("COPY patches/cognee_community_hybrid_adapter_falkor-0.4.0-py3-none-any.whl")
    pos_wheel_install = content.find("cognee_community_hybrid_adapter_falkor-0.4.0-py3-none-any.whl' | sha256sum -c")
    pos_patch_copy = content.find("COPY ./patches/patch_adapter.py /tmp/patch_adapter.py")
    pos_patch_run = content.find("/app/.venv/bin/python /tmp/patch_adapter.py")

    assert pos_wheel_copy != -1, "wheel copy not found"
    assert pos_wheel_install != -1, "wheel install not found"
    assert pos_patch_copy != -1, "patch_adapter copy not found"
    assert pos_patch_run != -1, "patch_adapter run not found"

    assert pos_wheel_copy < pos_wheel_install < pos_patch_copy < pos_patch_run, (
        f"Order violated: wheel_copy({pos_wheel_copy}) < wheel_install({pos_wheel_install}) < "
        f"patch_copy({pos_patch_copy}) < patch_run({pos_patch_run})"
    )
