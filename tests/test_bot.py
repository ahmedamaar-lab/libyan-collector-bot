import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import bot
CONFIG = json.loads((bot.ROOT / 'config.json').read_text())

def listing(title='Libya vintage pocket watch', item_id='v1|123|0'):
    return {'title': title, 'itemId': item_id, 'itemWebUrl': 'https://www.ebay.it/itm/123',
            'price': {'value': '80', 'currency': 'EUR'}}

class BehaviorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state_patch = patch.object(bot, 'STATE', Path(self.temp.name) / 'state.json')
        self.state_patch.start()
        self.config = copy.deepcopy(CONFIG)
        self.config['marketplaces'] = ['EBAY_US', 'EBAY_IT']
        self.config['queries'] = ['Libya']
    def tearDown(self):
        self.state_patch.stop()
        self.temp.cleanup()
    def test_multilingual(self):
        for title in ['Libia orologio', 'Libye carte ancienne', 'Libyen Schallplatte', 'ليبيا كتاب']:
            self.assertEqual(bot.classify(listing(title), CONFIG)['score'], 4)
    def test_exclusions(self):
        for title in ['Libya stamps vintage', 'Libia francobolli', 'Libyen Briefmarken',
                      'Libyan desert glass antique', 'Tripoli Lebanon vintage map']:
            self.assertIsNone(bot.classify(listing(title), CONFIG))
    def test_clothing_without_provenance(self):
        self.assertEqual(bot.classify(listing('Antique embroidered burnous'), CONFIG)['score'], 2)
    def test_geography_alone(self):
        self.assertIsNone(bot.classify(listing('Tripoli new mug'), CONFIG))
    def test_book_watchlist(self):
        config = copy.deepcopy(CONFIG)
        config['book_watchlist'] = ['Test Book Title']
        self.assertEqual(bot.classify(listing('Rare Test Book Title'), config)['score'], 5)
    def test_variation_duplicates(self):
        self.assertEqual(bot.identity(listing(item_id='v1|123|0')),
                         bot.identity(listing(item_id='v1|123|456')))
    @patch.object(bot, 'send')
    @patch.object(bot, 'ebay_token', return_value='fake')
    def test_baseline_then_alert_once(self, token, send):
        state = bot.load_state()
        with patch.object(bot, 'search', return_value=[listing()]):
            bot.scan(state, self.config)
        self.assertEqual(send.call_count, 1)
        send.reset_mock()
        with patch.object(bot, 'search', return_value=[listing(), listing(item_id='v1|999|0')]):
            bot.scan(state, self.config)
            bot.scan(state, self.config)
        self.assertEqual(send.call_count, 1)
        self.assertNotIn('999', bot.load_state()['pending'])
        self.assertIn('999', bot.load_state()['seen'])
        bot.digest(state, self.config, force=True)
        self.assertEqual(send.call_count, 1)
    @patch.object(bot, 'ebay_token', return_value='fake')
    def test_ambiguous_send_failure_is_not_retried(self, token):
        state = bot.load_state()
        state['seeded'] = True
        with patch.object(bot, 'search', return_value=[listing()]), patch.object(bot, 'send', side_effect=bot.BotError('failed')):
            with self.assertRaises(bot.BotError):
                bot.scan(state, self.config)
        self.assertNotIn('123', bot.load_state()['pending'])
        self.assertIn('123', bot.load_state()['seen'])
        with patch.object(bot, 'search', return_value=[listing()]), patch.object(bot, 'send') as send:
            bot.scan(bot.load_state(), self.config)
            send.assert_not_called()
    @patch.object(bot, 'ebay_token', return_value='fake')
    def test_fetch_failure_leaves_baseline(self, token):
        state = bot.load_state()
        with patch.object(bot, 'search', side_effect=bot.BotError('failed')):
            with self.assertRaises(bot.BotError):
                bot.scan(state, self.config)
        self.assertFalse(state['seeded'])
        self.assertFalse(state['seen'])
    def test_partial_digest_progress(self):
        state = bot.load_state()
        state['seeded'] = True
        entry = bot.record(listing('Antique embroidered burnous'), 'EBAY_IT', {'score': 2, 'reason': 'lead'})
        state['pending'] = {key: {**entry, 'instant_sent': False} for key in ['1', '2']}
        with patch.object(bot, 'send', side_effect=[None, bot.BotError('failed')]):
            with self.assertRaises(bot.BotError):
                bot.digest(state, CONFIG, force=True)
        self.assertEqual(bot.load_state()['pending'], {})
        self.assertNotIn('last_digest', bot.load_state())
    @patch.object(bot, 'send')
    def test_legacy_alerted_queue_is_discarded_without_repeats(self, send):
        state = bot.load_state()
        state['seeded'] = True
        old = bot.record(listing(), 'EBAY_IT', {'score': 4})
        state['seen']['123'] = 'old'
        state['pending']['123'] = {**old, 'instant_sent': True}
        bot.digest(state, CONFIG, force=True)
        bot.digest(state, CONFIG, force=True)
        self.assertEqual(bot.load_state()['pending'], {})
        self.assertIn('123', bot.load_state()['seen'])
        send.assert_not_called()
    @patch.object(bot, 'send')
    def test_empty_digest_is_silent(self, send):
        bot.digest(bot.load_state(), CONFIG, force=True)
        send.assert_not_called()
    def test_four_line_message_and_listing_button(self):
        item = listing()
        entry = bot.record(item, 'EBAY_IT', bot.classify(item, CONFIG))
        self.assertEqual(bot.message(entry),
                         'Type: Watch\nTitle: Libya vintage pocket watch\n'
                         'Brief Description: Libya-related watch listing.\nCountry: Unknown')
        entry['country'] = 'IT'
        self.assertTrue(bot.message(entry).endswith('Country: Italy'))
        with patch.dict('os.environ', {'TELEGRAM_CHAT_ID': 'fake'}), patch.object(bot, 'telegram') as telegram, patch.object(bot.time, 'sleep'):
            bot.send(bot.message(entry), url=entry['url'])
        payload = telegram.call_args.args[1]
        self.assertEqual(payload['reply_markup']['inline_keyboard'][0][0],
                         {'text': 'Open listing', 'url': entry['url']})
    @patch.object(bot, 'send')
    def test_failed_claim_save_never_sends(self, send):
        state = bot.load_state()
        state['pending']['123'] = bot.record(listing(), 'EBAY_IT', {'score': 4})
        with patch.object(bot, 'save_state', side_effect=bot.BotError('conflict')):
            with self.assertRaises(bot.BotError):
                bot.deliver_once(state, '123')
        send.assert_not_called()
    def test_corrupt_state_fails_closed(self):
        bot.STATE.write_text('{broken')
        with self.assertRaises(bot.BotError):
            bot.load_state()
    def test_errors_do_not_leak_tokens(self):
        from urllib.error import HTTPError
        with patch.object(bot, 'urlopen', side_effect=HTTPError('https://api.telegram.org/botSECRET', 403, 'secret', {}, None)):
            with self.assertRaises(bot.BotError) as caught:
                bot.request_json('https://api.telegram.org/botSECRET', service='Telegram')
        self.assertNotIn('SECRET', str(caught.exception))

if __name__ == '__main__':
    unittest.main()
