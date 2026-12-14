from wish_test.server import ServerTestCase


class GenerationServicePresetsTests(ServerTestCase):
    def test_catalog_groups_keep_model_contracts_and_existing_template_ids(self):
        before = self.api('GET', '/api/config')
        families = {
            'bfl_images': {'bfl_images', 'bfl_fill_images'},
            'gemini_images': {'gemini_images', 'gemini_interactions_images'},
        }
        presets = self.api('GET', '/api/image-presets')['presets']
        for family, ids in families.items():
            members = [p for p in presets if p.get('service', {}).get('id') == family]
            self.assertEqual({p['id'] for p in members}, ids)
            self.assertIn(family, ids, 'canonical default is a valid existing template')
            self.assertEqual(len({p['service']['name'] for p in members}), 1)
            self.assertEqual(len({p['base_url'] for p in members}), 1)
            self.assertEqual(len({tuple(p['account_presets']) for p in members}), 1)
            self.assertEqual(len({p.get('kind', 'image') for p in members}), 1)
        self.assertEqual(self.api('GET', '/api/config'), before, 'catalog reads do not migrate or mutate config')

    def test_existing_and_selected_model_templates_round_trip_without_rewriting(self):
        settings = self.api('GET', '/api/config')
        config = settings['config']
        ids = ['bfl_images', 'bfl_fill_images', 'gemini_images', 'gemini_interactions_images']
        catalog = {p['id']: p for p in self.api('GET', '/api/image-presets')['presets']}
        section = 'image_generation'
        config[section] = {'order': ids, 'providers': {}}
        for id in ids:
            preset = catalog[id]
            account = preset['account_presets'][0]
            config['accounts'][account] = {'name': account, 'preset': account, 'api_key': 'fixture-only'}
            config[section]['providers'][id] = {
                'preset': id, 'model': preset['model'], 'credential_id': account,
                'proxy_enabled': False, 'base_url': 'http://127.0.0.1:9', 'parameters': {},
            }
        self.api('PUT', '/api/config', settings)
        saved = self.api('GET', '/api/config')['config']
        self.assertEqual(saved[section]['order'], ids)
        self.assertNotIn('video_generation', saved)
        for id, original in config[section]['providers'].items():
            for field, value in original.items():
                self.assertEqual(saved[section]['providers'][id][field], value, (id, field))

    def test_grouped_models_keep_distinct_capabilities(self):
        images = {p['id']: p for p in self.api('GET', '/api/image-presets')['presets']}
        self.assertFalse(images['bfl_images']['image_required'])
        self.assertTrue(images['bfl_fill_images']['image_required'])
        self.assertNotEqual(images['gemini_images']['path'], images['gemini_interactions_images']['path'])
