"""Libyan collectibles discovery. Python 3.12+, standard library only."""
import argparse
import base64
import json
import os
from pathlib import Path
import re
import sys
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'data/state.json'
BRIDGE = os.environ.get('COLLECTOR_URL', '').rstrip('/')
REVISION = None


class BotError(Exception):
    pass


def required(name):
    value = os.environ.get(name, '').strip()
    if not value:
        raise BotError(f'Missing GitHub Actions secret: {name}')
    return value


def request_json(url, headers=None, data=None, service='API', retry=True):
    # Never include URLs, request bodies, responses, or exception strings in logs:
    # Telegram URLs contain the bot token.
    for attempt in range(3 if retry else 1):
        try:
            req = Request(url, headers={'User-Agent': 'LibyanCollectorBot/1.0', **(headers or {})}, data=data)
            with urlopen(req, timeout=30) as response:
                return json.load(response)
        except HTTPError as exc:
            code = exc.code
            if retry and (code == 429 or code >= 500) and attempt < 2:
                try:
                    delay = min(60, max(1, int(exc.headers.get('Retry-After', '5'))))
                except ValueError:
                    delay = 5
                time.sleep(delay)
                continue
            hint = ''
            if service == 'eBay' and code in (401, 403):
                hint = ' Check production keys and Browse API production access.'
            if service == 'Telegram':
                hint = ' Check the token, chat ID, and that you pressed Start.'
            raise BotError(f'{service} returned HTTP {code}.{hint}') from None
        except (URLError, TimeoutError, OSError, ValueError):
            if retry and attempt < 2:
                time.sleep(3)
                continue
            raise BotError(f'{service} network or JSON response failure.') from None


def telegram(method, payload, retry=True):
    token = required('TELEGRAM_BOT_TOKEN')
    result = request_json(f'https://api.telegram.org/bot{token}/{method}',
                          {'Content-Type': 'application/json'},
                          json.dumps(payload).encode(), 'Telegram', retry)
    if not result.get('ok'):
        raise BotError('Telegram rejected the request. Check bot configuration.')
    return result['result']


def send(text, url=None):
    # Do not automatically retry sends: a timeout can occur after delivery.
    payload = {'chat_id': required('TELEGRAM_CHAT_ID'), 'text': text[:4000],
               'link_preview_options': {'is_disabled': True}}
    if url:
        payload['reply_markup'] = {'inline_keyboard': [[{'text': 'Open listing', 'url': url}]]}
    telegram('sendMessage', payload, retry=False)
    time.sleep(0.1)


def bridge_request(path, payload=None):
    # Ask GitHub for a short-lived workflow identity, never an eBay credential.
    oidc_url = required('ACTIONS_ID_TOKEN_REQUEST_URL')
    oidc = request_json(oidc_url + '&' + urlencode({'audience': BRIDGE + '/'}),
                        {'Authorization': 'Bearer ' + required('ACTIONS_ID_TOKEN_REQUEST_TOKEN')},
                        service='GitHub identity')
    result = request_json(BRIDGE + path,
                          {'Authorization': 'Bearer ' + oidc['value'], 'Content-Type': 'application/json'},
                          json.dumps(payload).encode() if payload is not None else None,
                          service='Collector bridge', retry=payload is None)
    if result.get('error'):
        raise BotError('Collector bridge rejected the request.')
    return result


def load_state():
    global REVISION
    if BRIDGE:
        result = bridge_request('/collector/state')
        REVISION = result['revision']
        return result['state']
    if not STATE.exists():
        return {'version': 1, 'seeded': False, 'seen': {}, 'pending': {}}
    try:
        state = json.loads(STATE.read_text())
        if state['version'] != 1 or not isinstance(state['seen'], dict) or not isinstance(state['pending'], dict):
            raise ValueError()
        return state
    except (ValueError, KeyError):
        raise BotError('Invalid state.json; restore the previous state commit before scanning.') from None


def save_state(state):
    global REVISION
    if BRIDGE:
        result = bridge_request('/collector/state', {'state': state, 'revision': REVISION})
        REVISION = result['revision']
        return
    STATE.parent.mkdir(exist_ok=True)
    temp = STATE.with_suffix('.tmp')
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n')
    temp.replace(STATE)


def match(text, terms):
    return any(re.search(r'(?<!\w)' + re.escape(t.casefold()) + r'(?!\w)', text.casefold()) for t in terms)


def classify(item, config):
    title = item.get('title', '')
    categories = ' '.join(c.get('categoryName', '') for c in item.get('categories', []))
    if match(title + ' ' + categories, config['exclude_terms']):
        return None
    geo = match(title, config['geography_terms'])
    groups = [name for name, terms in config['interest_terms'].items() if match(title, terms)]
    watched = match(title, config.get('book_watchlist', [])) if config.get('book_watchlist') else False
    clothing_lead = match(title, config['clothing_lead_terms'])
    if not watched and not (geo and groups) and not clothing_lead:
        return None
    reasons = []
    if geo:
        reasons.append('Libyan place/name in title')
    if groups:
        reasons.append(', '.join(groups))
    if watched:
        reasons.append('book watchlist match')
    if clothing_lead and not geo:
        reasons.append('regional clothing lead; Libya unconfirmed')
    kind = next((name for name in ['clothing', 'watches', 'vinyl', 'maps', 'books']
                 if name in groups), 'vintage')
    if watched:
        kind = 'books'
    elif clothing_lead:
        kind = 'clothing'
    labels = {'clothing': 'Clothing', 'watches': 'Watch', 'vinyl': 'Vinyl',
              'maps': 'Map', 'books': 'Book', 'vintage': 'Vintage Object'}
    description = ('Regional clothing; Libyan origin unconfirmed.' if clothing_lead and not geo
                   else ('Book watchlist match.' if watched else f'Libya-related {labels[kind].lower()} listing.'))
    return {'score': 5 if watched else (4 if geo and groups else 2),
            'type': labels[kind], 'description': description,
            'reason': '; '.join(reasons)}


def identity(item):
    # Collapse marketplace duplicates and item variations to the listing ID.
    if item.get('legacyItemId'):
        return str(item['legacyItemId'])
    raw = item['itemId']
    parts = raw.split('|')
    return parts[1] if len(parts) > 1 else raw


def record(item, marketplace, result):
    url = item.get('itemWebUrl', '')
    host = (urlparse(url).hostname or '').lower()
    if not host.startswith('www.ebay.') and not host.startswith('ebay.'):
        url = ''
    return {'title': item.get('title', '')[:250], 'url': url,
            'seller_ref': item.get('seller_ref'),
            'country': item.get('itemLocation', {}).get('country', '?'),
            'score': result['score'], 'type': result.get('type', 'Vintage Object'),
            'description': result.get('description', 'Libya-related collectible listing.')}


def message(item):
    countries = {'?': 'Unknown', 'US': 'United States', 'IT': 'Italy', 'DE': 'Germany', 'FR': 'France',
                 'GB': 'United Kingdom', 'ES': 'Spain', 'CA': 'Canada', 'AU': 'Australia',
                 'LY': 'Libya', 'NL': 'Netherlands', 'BE': 'Belgium', 'AT': 'Austria',
                 'CH': 'Switzerland', 'TR': 'Turkey', 'GR': 'Greece', 'MT': 'Malta',
                 'PT': 'Portugal', 'PL': 'Poland', 'TN': 'Tunisia', 'EG': 'Egypt'}
    clean = lambda value: ' '.join(str(value).split())
    country = countries.get(item.get('country'), item.get('country') or 'Unknown')
    return (f"Type: {clean(item['type'])}\nTitle: {clean(item['title'])}\n"
            f"Brief Description: {clean(item['description'])}\nCountry: {clean(country)}")


def clean_pending(state, config):
    # Migrate the old digest queue: previously sent records must never be sent again.
    for key, item in list(state['pending'].items()):
        if item.get('instant_sent') or item.get('delivery_attempted'):
            del state['pending'][key]
            continue
        result = classify({'title': item.get('title', '')}, config)
        if result is None:
            del state['pending'][key]
            continue
        item.update({name: result[name] for name in ['score', 'type', 'description']})
        for name in ['instant_sent', 'reason', 'price', 'marketplace', 'formats', 'end', 'discovered']:
            item.pop(name, None)


def deliver_once(state, key):
    # Persist the delivery claim BEFORE Telegram. A crash or ambiguous timeout
    # may miss a message, but cannot cause the same listing to be sent again.
    item = state['pending'].pop(key)
    save_state(state)
    send(message(item), url=item.get('url'))


def ebay_token():
    if BRIDGE:
        return 'bridge-managed'
    credentials = required('EBAY_CLIENT_ID') + ':' + required('EBAY_CLIENT_SECRET')
    response = request_json('https://api.ebay.com/identity/v1/oauth2/token',
                            {'Authorization': 'Basic ' + base64.b64encode(credentials.encode()).decode(),
                             'Content-Type': 'application/x-www-form-urlencoded'},
                            urlencode({'grant_type': 'client_credentials',
                                       'scope': 'https://api.ebay.com/oauth/api_scope'}).encode(), 'eBay')
    if not response.get('access_token'):
        raise BotError('eBay did not return an application token.')
    return response['access_token']


def search(token, market, query, config):
    for page in range(config['max_pages']):
        params = {'q': query, 'sort': 'newlyListed', 'limit': config['page_size'],
                  'offset': page * config['page_size'],
                  'filter': 'buyingOptions:{FIXED_PRICE|AUCTION|BEST_OFFER}'}
        if BRIDGE:
            response = bridge_request('/collector/search?' + urlencode({
                'q': query, 'market': market, 'limit': config['page_size'],
                'offset': page * config['page_size']}))
        else:
            response = request_json('https://api.ebay.com/buy/browse/v1/item_summary/search?' + urlencode(params),
                                    {'Authorization': 'Bearer ' + token,
                                     'X-EBAY-C-MARKETPLACE-ID': market}, service='eBay')
        yield from response.get('itemSummaries', [])
        if not response.get('next'):
            return
        if page + 1 == config['max_pages']:
            print(f'WARNING: page cap reached for {market}; query {query!r}. Some listings may be missed.')
        time.sleep(0.15)


def scan(state, config):
    token = ebay_token()
    found = {}
    # Fetch every configured search before sending or changing baseline state.
    # An API failure leaves the prior baseline intact.
    for market in config['marketplaces']:
        for query in config['queries'] + config.get('book_watchlist', []):
            for item in search(token, market, query, config):
                result = classify(item, config)
                if result:
                    key = identity(item)
                    candidate = record(item, market, result)
                    if key not in found or candidate['score'] > found[key]['score']:
                        found[key] = candidate
    clean_pending(state, config)
    now = datetime.now(timezone.utc).isoformat()
    if not state['seeded']:
        state['seen'].update({key: now for key in found})
        state['seeded'] = True
        save_state(state)
        send(f'Initial scan complete: {len(found)} matching existing listings recorded. '
             'They are the starting baseline. Future newly discovered matches will be alerted; '
             'discovery does not establish authenticity or rarity.')
        return
    for key, item in found.items():
        if key not in state['seen']:
            state['seen'][key] = now
            state['pending'][key] = item
    save_state(state)
    if BRIDGE:
        state.update(load_state())
    delivered = 0
    for key, item in list(state['pending'].items()):
        if item['score'] >= config['instant_threshold']:
            if delivered >= config['max_instant_per_run']:
                break
            deliver_once(state, key)
            delivered += 1
    print(f'Scan complete: {len(found)} matches; {delivered} instant alerts delivered.')


def digest(state, config, force=False):
    if BRIDGE:
        state.update(load_state())
    local = datetime.now(ZoneInfo(config['timezone']))
    day = local.date().isoformat()
    if not force and (local.hour < config['digest_hour'] or state.get('last_digest') == day):
        return
    clean_pending(state, config)
    eligible = [key for key, item in state['pending'].items()
                if item['score'] < config['instant_threshold']]
    # The daily queue contains only lower-confidence listings never alerted before.
    # Stay silent when it is empty.
    for key in eligible[:config['max_digest_per_run']]:
        deliver_once(state, key)
    if len(eligible) <= config['max_digest_per_run']:
        state['last_digest'] = day
    save_state(state)
    print('Daily queue processing complete.')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['test', 'chat-id', 'scan', 'digest'])
    args = parser.parse_args()
    if args.mode == 'chat-id':
        updates = telegram('getUpdates', {'timeout': 0, 'allowed_updates': ['message']})
        chats = sorted({str(u['message']['chat']['id']) for u in updates
                        if u.get('message', {}).get('chat', {}).get('type') == 'private'})
        if not chats:
            raise BotError('Send /start or hello to your bot in Telegram now, then run chat-id again.')
        print('Private chat IDs (choose yours and save as TELEGRAM_CHAT_ID): ' + ', '.join(chats))
        print('No tokens, usernames, or message contents are printed.')
        return
    if args.mode == 'test':
        send('Libyan Collector Bot is connected to Telegram. eBay search is not enabled by this test.')
        print('Telegram test delivered.')
        return
    if os.environ.get('GITHUB_ACTIONS') == 'true' and not BRIDGE:
        raise BotError('COLLECTOR_URL must be configured for production scans.')
    config = json.loads((ROOT / 'config.json').read_text())
    state = load_state()
    if args.mode == 'scan':
        scan(state, config)
        digest(state, config)
    else:
        digest(state, config, force=True)


if __name__ == '__main__':
    try:
        main()
    except BotError as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        sys.exit(1)
