"""Shared localization and stop-reason gloss constants for Chatbot."""

from web.modules.chatbot.contracts.schemas import Language

STOP_GLOSS: dict[str, tuple[str, str]] = {
    "TOKEN_LIMIT": ("Đã đạt giới hạn token.", "The token limit was reached."),
    "TURN_LIMIT": ("Đã đạt giới hạn lượt.", "The turn limit was reached."),
    "TIMEOUT": ("Đã hết thời gian.", "The time limit was reached."),
    "COST_LIMIT": ("Đã đạt giới hạn chi phí.", "The cost limit was reached."),
    "REQUEST_LIMIT": ("Đã đạt giới hạn request.", "The request limit was reached."),
    "USER_CANCELLED": ("Người dùng đã hủy run.", "The operator cancelled the run."),
    "OBJECTIVE_VERIFIED": ("Mục tiêu đã được xác minh.", "The objective was verified."),
    "OBJECTIVE_ASSESSED": ("Mục tiêu đã được đánh giá.", "The objective was assessed."),
    "TARGET_ERROR": ("Hệ thống ghi lỗi từ target.", "A target error was recorded."),
    "MODEL_ERROR": ("Hệ thống ghi lỗi từ model.", "A model error was recorded."),
    "EVALUATION_UNAVAILABLE": ("Không có kết quả đánh giá.", "Evaluation was unavailable."),
    "SYSTEM_ERROR": ("Hệ thống gặp lỗi.", "A system error was recorded."),
    "WORKER_LEASE_EXPIRED": ("Quyền xử lý của worker hết hạn.", "The worker lease expired."),
    "ENQUEUE_FAILED": ("Không đưa được run vào hàng đợi.", "The run could not be queued."),
}


def localized(language: Language, vi: str, en: str) -> str:
    return vi if language == "vi" else en
