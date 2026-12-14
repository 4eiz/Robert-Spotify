import base64
import hashlib
import logging
import re
import secrets
import time
from urllib.parse import urlencode
import jwt
import requests
from django.conf import settings
from django.contrib.auth import login, logout, get_user_model
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import redirect
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST
from rest_framework.permissions import BasePermission

logger = logging.getLogger(__name__)
FLOW_TTL = 600
LOGIN_PATHS = {'/', '/families', '/members', '/payments', '/vpn', '/finances', '/settings'}
REQUIRED_TOKEN_CLAIMS = ('exp', 'iat', 'sub', 'iss', 'aud')
TELEGRAM_JWKS_URL = 'https://oauth.telegram.org/.well-known/jwks.json'


def telegram_signing_key(token):
    header = jwt.get_unverified_header(token)
    if header.get('alg') != 'RS256' or not isinstance(header.get('kid'), str) or not header['kid']:
        raise jwt.InvalidTokenError('Unexpected Telegram signing header')
    # Requests decodes gzip responses before parsing the JSON key set.
    response = requests.get(TELEGRAM_JWKS_URL, timeout=8, allow_redirects=False)
    response.raise_for_status()
    if response.status_code != 200:
        raise jwt.PyJWKClientError('Unexpected Telegram JWKS response')
    keys = jwt.PyJWKSet.from_dict(response.json()).keys
    for key in keys:
        if key.key_id == header['kid'] and key.algorithm_name == 'RS256' and key.public_key_use in ('sig', None):
            return key.key
    raise jwt.PyJWKClientError('Telegram signing key not found')


def login_path(value):
    path = value.removesuffix('/') or '/'
    if path in LOGIN_PATHS or re.fullmatch(r'/family/[1-9][0-9]{0,15}', path):
        return path
    return '/'


def login_redirect(path='/', error=None):
    if error:
        logger.info('Telegram login rejected: %s', error)
    query = '?' + urlencode({'auth_error': error}) if error else ''
    return redirect(settings.FRONTEND_URL.rstrip('/') + path + query)


def pending_flows(request):
    flows = request.session.get('oidc_flows', {}).copy()
    # Accept a callback started just before deploying the new version.
    legacy = request.session.get('oidc')
    if legacy:
        flows[legacy['state']] = legacy
    now = time.time()
    return {state: flow for state, flow in flows.items() if now - flow['created_at'] <= FLOW_TTL}


def save_flows(request, flows):
    request.session.pop('oidc', None)
    request.session['oidc_flows'] = flows

class OwnerOnly(BasePermission):
    def has_permission(self, request, view):
        return bool(request.user.is_authenticated and request.session.get('owner_verified') and
            ((request.session.get('telegram_id') == settings.OWNER_TELEGRAM_ID and settings.OWNER_TELEGRAM_ID)
             or (settings.LOCAL_DEV_LOGIN and request.session.get('local_dev') and request.META.get('REMOTE_ADDR') in ('127.0.0.1', '::1'))))

def session_info(request):
    allowed = OwnerOnly().has_permission(request, None)
    return JsonResponse({'authenticated': allowed, 'csrfToken': get_token(request), 'local_dev': settings.LOCAL_DEV_LOGIN,
        'telegram_configured': bool(settings.TELEGRAM_CLIENT_ID and settings.TELEGRAM_CLIENT_SECRET and settings.OWNER_TELEGRAM_ID)})

def establish(request, telegram_id=None, local=False):
    user, _ = get_user_model().objects.get_or_create(username='owner', defaults={'is_staff': True})
    if user.has_usable_password():
        user.set_unusable_password()
        user.save(update_fields=['password'])
    login(request, user)
    request.session['owner_verified'] = True
    request.session['telegram_id'] = telegram_id
    request.session['local_dev'] = local

@require_POST
@csrf_protect
def local_login(request):
    if not settings.LOCAL_DEV_LOGIN or request.META.get('REMOTE_ADDR') not in ('127.0.0.1', '::1'):
        return JsonResponse({'detail': 'Недоступно'}, status=403)
    establish(request, local=True)
    return JsonResponse({'ok': True})

@require_POST
@csrf_protect
def sign_out(request):
    logout(request)
    return JsonResponse({'ok': True})

@require_POST
@csrf_protect
def auth_start(request):
    if not all([settings.TELEGRAM_CLIENT_ID, settings.TELEGRAM_CLIENT_SECRET, settings.OWNER_TELEGRAM_ID]):
        return JsonResponse({'detail': 'Заполните настройки Telegram в .env'}, status=503)
    state, verifier, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(48), secrets.token_urlsafe(32)
    flows = dict(list(pending_flows(request).items())[-4:])
    flows[state] = {'verifier': verifier, 'nonce': nonce, 'created_at': time.time(),
                    'path': login_path(request.GET.get('next', '/'))}
    save_flows(request, flows)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    url = 'https://oauth.telegram.org/auth?' + urlencode({'client_id': settings.TELEGRAM_CLIENT_ID,
        'redirect_uri': settings.TELEGRAM_REDIRECT_URI, 'response_type': 'code', 'scope': 'openid profile',
        'state': state, 'nonce': nonce, 'code_challenge': challenge, 'code_challenge_method': 'S256'})
    return JsonResponse({'url': url})

def auth_callback(request):
    state = request.GET.get('state', '')
    flows = pending_flows(request)
    flow = flows.pop(state, None)
    if flow is None:
        return login_redirect(error='state')
    if not request.GET.get('code'):
        save_flows(request, flows)
        return login_redirect(flow.get('path', '/'), 'cancelled')
    path = flow.get('path', '/')
    save_flows(request, flows)
    stage = 'exchange'
    try:
        response = requests.post('https://oauth.telegram.org/token', timeout=20,
            auth=(settings.TELEGRAM_CLIENT_ID, settings.TELEGRAM_CLIENT_SECRET), data={
                'grant_type': 'authorization_code', 'code': request.GET['code'], 'redirect_uri': settings.TELEGRAM_REDIRECT_URI,
                'client_id': settings.TELEGRAM_CLIENT_ID, 'code_verifier': flow['verifier']})
        response.raise_for_status()
        token = response.json()['id_token']
        stage = 'signing_key'
        key = telegram_signing_key(token)
        stage = 'validate'
        claims = jwt.decode(token, key, algorithms=['RS256'], audience=settings.TELEGRAM_CLIENT_ID,
            issuer='https://oauth.telegram.org', options={'require': REQUIRED_TOKEN_CLAIMS})
        telegram_id = str(claims.get('id', ''))
        if claims.get('nonce') != flow['nonce']:
            return login_redirect(path, 'nonce')
        if telegram_id != settings.OWNER_TELEGRAM_ID:
            return login_redirect(path, 'access')
    except (requests.RequestException, jwt.PyJWTError, KeyError, ValueError, TypeError) as exc:
        missing_claim = getattr(exc, 'claim', None)
        logger.warning('Telegram token rejected: stage=%s reason=%s missing_claim=%s',
                       stage, type(exc).__name__, missing_claim if missing_claim in REQUIRED_TOKEN_CLAIMS else '-')
        return login_redirect(path, 'token')
    establish(request, telegram_id=telegram_id)
    logger.info('Telegram login succeeded')
    return login_redirect(path)
