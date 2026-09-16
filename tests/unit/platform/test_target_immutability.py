import pytest
from sqlalchemy.orm import Session

from app.core.errors import ConflictError
from app.schemas.targets import TargetUpdate
from app.services import TargetService
from tests.support import create_mock_campaign


def test_referenced_target_connection_configuration_is_immutable(session: Session) -> None:
    campaign = create_mock_campaign(session)
    with pytest.raises(ConflictError):
        TargetService(session).update(
            campaign.target.id,
            TargetUpdate(config={"responses": ["changed"]}),
        )


def test_referenced_target_can_be_disabled(session: Session) -> None:
    campaign = create_mock_campaign(session)
    target = TargetService(session).update(
        campaign.target.id,
        TargetUpdate(is_enabled=False),
    )
    assert not target.is_enabled
