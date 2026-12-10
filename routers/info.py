"""WebAPI for machine information.

GET /api/info/sw_version  report the software version (settings.SW_VERSION).

The route answers HTTP 200 with the same envelope as the /api/led routes:
    {'Success': bool, 'State': 'OK'|'NG', 'ErrorCode': int, 'Message': str,
     'SW_VERSION': str}

Unlike /api/led, this endpoint needs no connected board and is available in
both GEM300 (DEVICE_TYPE=0) and AEI (DEVICE_TYPE=1) modes.
"""

from fastapi import APIRouter

from config import settings

router = APIRouter(prefix='/api/info')


def _envelope(success, error_code=0, message=''):
    """The shared WebAPI response envelope (Success/State/ErrorCode/Message)."""
    return {
        'Success': success,
        'State': 'OK' if success else 'NG',
        'ErrorCode': error_code,
        'Message': message,
    }


@router.get('/sw_version')
async def get_sw_version():
    return {**_envelope(True), 'SW_VERSION': settings.SW_VERSION}
