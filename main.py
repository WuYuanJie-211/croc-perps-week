"""Sandbox entrypoint: copy PREDICTED.json to /output/PREDICTED.json."""
import os


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "PREDICTED.json")
    with open(src, "rb") as f:
        payload = f.read()
    # Fail loudly on a corrupt bind file instead of copying garbage.
    import json
    json.loads(payload.decode("utf-8"))
    out_dir = os.environ.get("OUTPUT_DIR", "/output")
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, "PREDICTED.json")
    tmp = dst + ".tmp"
    with open(tmp, "wb") as f:
        f.write(payload)
    os.chmod(tmp, 0o644)
    os.replace(tmp, dst)
    os.chmod(dst, 0o644)


if __name__ == "__main__":
    main()
