"""Test that Dockerfile and Dockerfile.worker carry the same pinned deno."""

from pathlib import Path


def test_dockerfiles_pin_deno_by_digest() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    pins: list[str] = []

    for name in ("Dockerfile", "Dockerfile.worker"):
        text = (repo_root / name).read_text(encoding="utf-8")
        lines = [
            line.strip()
            for line in text.splitlines()
            if line.strip().startswith("COPY --from=denoland/deno:")
        ]
        assert len(lines) == 1, (
            f"Expected exactly 1 deno line in {name}, found {len(lines)}"
        )
        assert "@sha256:" in lines[0], (
            f"Expected a digest pin '@sha256:' in {name}, got: {lines[0]}"
        )
        pins.append(lines[0])

    assert pins[0] == pins[1], f"Both images must carry the same deno, got: {pins}"
