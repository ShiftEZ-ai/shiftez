"""The words that the review of a returned rota workbook uses, for the domain and for the API schemas."""
from typing import Literal

ContinuityAction = Literal['replace', 'absent', 'extra']
ContinuityStatus = Literal['ready', 'hold', 'correction', 'recorded', 'pending', 'duplicate', 'decision', 'blocked']
ContinuityTiming = Literal['future', 'in_progress', 'ended']
