"""오프라인 준비 도구: Stack 구성 ZIP 과 SSH 공개 키로 해시를 계산하고 구성을 점검한다.

OCI·GitHub 를 호출하지 않는다. 사용: python scripts/prepare_target.py stack.zip existing.pub
"""

import hashlib
import io
import json
import re
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from oci_retry import VAR_MEMORY, VAR_OCPUS, archived_digest  # noqa: E402


def inspect_config(blob):
    """구성 ZIP 의 .tf 를 읽어 필요한 변수·연결을 점검한다. (문제 목록 반환)"""
    text = ""
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for entry in archive.infolist():
            if entry.filename.endswith(".tf") and not entry.is_dir():
                text += archive.read(entry).decode("utf-8", errors="replace") + "\n"
    problems = []
    for name in (VAR_OCPUS, VAR_MEMORY):
        if not re.search(r'variable\s+"%s"' % name, text):
            problems.append(f'변수 "{name}" 선언이 없다')
        if not re.search(r"var\.%s\b" % name, text):
            problems.append(f"var.{name} 이 shape_config 에 연결되어 있지 않다")
    if re.search(r"(?m)^\s*fault_domain\s*=", text):
        problems.append("fault_domain 이 지정되어 있다 (자동 배치를 위해 제거)")
    if "VM.Standard.A1.Flex" not in text:
        problems.append("VM.Standard.A1.Flex 를 찾지 못했다")
    return problems


def main(argv):
    if len(argv) not in (2, 3):
        print("사용: prepare_target.py <stack.zip> [ssh_public_key.pub]")
        return 2
    blob = Path(argv[1]).read_bytes()
    out = {"config_sha256": archived_digest(blob), "config_problems": inspect_config(blob)}
    if len(argv) == 3:
        key = Path(argv[2]).read_text().strip()
        out["ssh_sha256"] = hashlib.sha256(key.encode()).hexdigest()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 1 if out["config_problems"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
