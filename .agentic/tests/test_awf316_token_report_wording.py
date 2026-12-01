"""Public text forecasts distinguish measured rough rates from assumptions."""
import json
import unittest

import test_awf316_on_demand as demand
from awf316_fixtures import prediction
from test_awf316_usage_metadata import sample


class TokenReportWordingTests(unittest.TestCase):
    setUp = demand.OnDemandTests.setUp
    invoke = demand.OnDemandTests.invoke
    inputs = demand.OnDemandTests.inputs

    def forecast_args(self, samples):
        args = self.inputs()
        forecast = prediction(samples=samples)
        (self.root / 'forecasts.json').write_text(json.dumps([forecast]), encoding='utf-8')
        return args, forecast

    def test_one_measured_sample_explains_rough_basis_in_public_text(self):
        args, forecast = self.forecast_args([sample()])
        self.assertEqual(('ROUGH', 200, 1),
                         (forecast['method'], forecast['tokens'], forecast['sample_count']))
        result = self.invoke(*args, '--format', 'text', '--group-by', 'ticket')
        self.assertEqual((0, b''), (result.returncode, result.stderr))
        text = result.stdout.decode('utf-8')
        self.assertIn('Forecast methods: ROUGH; ROUGH means measured rough rates', text)
        self.assertIn('forecast: 200;', text)
        self.assertIn('forecast revision 1: ROUGH; sample count: 1; ' + forecast['basis'], text)
        self.assertIn('1 finished comparable measured tickets', text)
        self.assertNotIn('assumed rate', text)
        self.assertNotIn('generic assumed tokens/hour', text)

    def test_zero_samples_explains_generic_assumed_basis_in_public_text(self):
        args, forecast = self.forecast_args([])
        self.assertEqual(('ROUGH', 100000, 0),
                         (forecast['method'], forecast['tokens'], forecast['sample_count']))
        result = self.invoke(*args, '--format', 'text', '--group-by', 'ticket')
        self.assertEqual((0, b''), (result.returncode, result.stderr))
        text = result.stdout.decode('utf-8')
        self.assertIn('illustrative generic rates at zero samples', text)
        self.assertIn('forecast revision 1: ROUGH; sample count: 0; ' + forecast['basis'], text)
        self.assertIn('generic assumed tokens/hour', text)
        self.assertNotIn('finished comparable measured tickets', text)


if __name__ == '__main__':
    unittest.main()
