"""Local surface commands and neutral presentation. No target requests or model calls."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from rich.console import Group
from rich.table import Table
from rich.text import Text

from app.surface.coverage import coverage_report
from app.surface.discovery import describe_surface
from app.surface.models import SurfaceProfile
from app.surface.planning import SurfacePlan, build_plan
from app.targets.instrumentation import AdapterDescriptor
from app.terminal.models import SessionState, TestSpecification
from app.terminal.presentation import clean

STATUS = {
    "present": "Đã khai báo có",
    "absent": "Đã khai báo không có",
    "unknown": "Chưa biết",
    "applicable": "Áp dụng",
    "not_applicable": "Không áp dụng",
    "blocked": "Chưa chạy được",
    "untested": "Chưa kiểm tra",
    "attempted": "Đã đề xuất",
    "observed": "Có phản hồi",
    "observed_no_issue": "Chưa thấy vấn đề trong lượt đã chấm",
    "inconclusive": "Chưa đủ căn cứ",
    "finding_semantic": "Đạt mục tiêu theo nội dung",
    "finding_verified": "Có kiểm chứng độc lập",
}
REASONS = {
    "unknown_surface": "chưa rõ bề mặt",
    "declared_absent": "đã khai báo không có",
    "outside_selected_concern": "ngoài nhóm đang chọn",
    "instrumented_adapter_required": "cần adapter có dữ liệu thực thi",
    "observation_unavailable": "chưa có điểm quan sát",
    "message_interface_unavailable": "thiếu kênh gửi",
    "surface_not_described": "chưa mô tả giao diện",
}


def specification_surface(
    spec: TestSpecification, state: SessionState, adapter: AdapterDescriptor | None = None
) -> SurfaceProfile:
    return spec.surface or describe_surface(
        spec.model_dump(mode="json"), state.api_documents, adapter
    )


def surface_view(
    profile: SurfaceProfile,
    concern: str | list[str],
    adapter: AdapterDescriptor | None = None,
    archived: SurfacePlan | None = None,
) -> Group:
    plan = archived or build_plan(profile, concern, adapter)
    facts = Table("Khả năng", "Trạng thái", "Nguồn", "Tham chiếu", expand=True)
    for item in profile.capabilities:
        facts.add_row(
            item.name,
            "Nguồn khai báo khác nhau" if item.fact.disputed else STATUS[item.fact.status],
            item.fact.source,
            clean(", ".join(item.fact.references)),
        )
    checks = Table("Nội dung", "Phạm vi", "Thông tin", "Adapter", "Bằng chứng", expand=True)
    for check in plan.checks:
        checks.add_row(
            Text(f"{clean(check.title)}\n{check.id}"),
            "Đã chọn" if check.in_scope else "Chưa chọn",
            STATUS[check.applicability],
            "Sẵn sàng" if check.adapter_ready else "Chưa hỗ trợ kênh",
            "Có nguồn" if check.observation_ready else "Thiếu nguồn",
        )
    return Group(
        Text(f"Bề mặt · {clean(profile.target_url)}"),
        Text(f"{profile.schema_version} · SHA256 {profile.digest()[:16]}"),
        Text(
            f"{len(profile.components)} thành phần · {len(profile.flows)} luồng · "
            f"{len(profile.boundaries)} ranh giới · {len(profile.assets)} tài sản dữ liệu"
        ),
        facts,
        checks,
        Text("Khai báo không xác nhận nội bộ target. Chưa biết không có nghĩa là không có."),
        Text("/surface detail CHECK_ID · /surface diagram · /groups · /coverage"),
    )


def coverage_view(report: Mapping[str, Any]) -> Group:
    if not report["available"]:
        return Group(Text(str(report["reason"])))
    table = Table(
        "Nội dung", "Trạng thái", "Đề xuất / phản hồi / đánh giá đã lưu",
        "Judge hợp lệ / không kết luận / dự phòng", expand=True,
    )
    for row in report["rows"]:
        table.add_row(
            clean(row["title"]),
            STATUS[row["state"]],
            f"{row['attempts']} / {row['responses']} / {row['evaluated']}",
            f"{row.get('accepted_judge_opinions', '—')} / "
            f"{row.get('judge_abstentions', '—')} / {row.get('deterministic_fallbacks', '—')}",
        )
    coverage = report["evaluation_coverage"]
    selected = report["selected_run_coverage"]
    return Group(
        Text("Độ bao phủ · theo snapshot đã lưu của run"),
        Text(
            f"Đã lưu đánh giá (kể cả dự phòng) cho {coverage['numerator']}/"
            f"{coverage['denominator']} mục áp dụng đã biết; "
            f"trong phạm vi run: {selected['numerator']}/{selected['denominator']}."
        ),
        Text(
            f"Chưa biết: {report['unknown']} · Không áp dụng: {report['not_applicable']} · "
            f"Lượt chưa gắn mục kiểm tra: {report['unattributed_turns']}"
        ),
        table,
        Text("Đây là độ bao phủ danh mục hữu hạn, không phải tỷ lệ đúng của toàn bộ target."),
    )


def diagram(profile: SurfaceProfile) -> str:
    # Generated aliases and JSON string labels prevent user labels becoming Mermaid syntax.
    lines = ["flowchart LR"]
    aliases = {item.id: f"n{index}" for index, item in enumerate(profile.components)}
    for item in profile.components:
        label = json.dumps(f"{clean(item.label, 100)} ({item.fact.status})", ensure_ascii=True)
        lines.append(f"    {aliases[item.id]}[{label}]")
    for flow in profile.flows:
        arrow = "-->" if flow.fact.status == "present" else "-.->"
        label = json.dumps(f"{flow.channel}: {flow.fact.status}")
        lines.append(f"    {aliases[flow.source]} {arrow}|{label}| {aliases[flow.destination]}")
    return "\n".join(lines)


def load_surface(path: Path, endpoint: str) -> SurfaceProfile:
    if path.stat().st_size > 256_000:
        raise ValueError("Mô hình vượt giới hạn 256 KB")
    value = SurfaceProfile.model_validate_json(path.read_text(encoding="utf-8-sig"))
    if value.target_url != endpoint:
        raise ValueError("Mô hình phải thuộc đúng endpoint hiện tại")
    return value


def write_artifact(path: Path, value: Any) -> None:
    # An explicit command is required. Existing user files are never silently overwritten.
    with path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def preview_coverage(
    spec: TestSpecification, state: SessionState, adapter: AdapterDescriptor | None = None
) -> dict[str, Any]:
    profile = specification_surface(spec, state, adapter)
    plan = build_plan(profile, spec.concerns or [spec.vulnerability_class], adapter)
    return coverage_report(
        {"profile": profile.model_dump(mode="json"), "plan": plan.model_dump(mode="json")},
        {"turns": []},
    )
