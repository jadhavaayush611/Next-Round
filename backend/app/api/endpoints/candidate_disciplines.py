from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_current_user
from app.models.user import User
from app.schemas.candidate_discipline import (
    CandidateDisciplinesResponse,
    CandidateDisciplinesUpdate,
)
from app.services.candidate_discipline_service import (
    CandidateDisciplineService,
    CandidateProfileNotFoundError,
    InvalidDisciplineSelectionError,
)

router = APIRouter()


@router.get(
    "",
    response_model=CandidateDisciplinesResponse,
    status_code=status.HTTP_200_OK,
    summary="Get current candidate disciplines",
)
def get_candidate_disciplines(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CandidateDisciplinesResponse:
    service = CandidateDisciplineService(db)
    return service.get_candidate_disciplines(current_user)


@router.put(
    "",
    response_model=CandidateDisciplinesResponse,
    status_code=status.HTTP_200_OK,
    summary="Replace candidate discipline selections",
)
def replace_candidate_disciplines(
    payload: CandidateDisciplinesUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CandidateDisciplinesResponse:
    service = CandidateDisciplineService(db)
    try:
        return service.replace_candidate_disciplines(current_user, payload)
    except CandidateProfileNotFoundError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err
    except InvalidDisciplineSelectionError as err:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(err),
        ) from err
