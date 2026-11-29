"""Unit tests for empty data URL handling in analyse_plate_step."""

import unittest
from unittest.mock import MagicMock, patch

from app.jusprin.plate_analysis_llm_module.analyse_plate_step import (
    PlateAnalysisResponseModel,
    _has_image_payload,
    analyse_plate_step,
)


class AnalysePlateStepImageGuardTest(unittest.TestCase):
    def _base_chat(self, images):
        return {
            'plates': [{'model_objects': [{'name': 'benchy.stl'}]}],
            'images': images,
        }

    def test_has_image_payload(self):
        self.assertFalse(_has_image_payload('data:image/jpeg;base64,'))
        self.assertFalse(_has_image_payload('DATA:image/png;base64,   '))
        self.assertFalse(_has_image_payload('data:image/jpeg;base64'))
        self.assertFalse(_has_image_payload('   '))
        self.assertFalse(_has_image_payload(None))
        self.assertTrue(_has_image_payload('data:image/jpeg;base64,/9j/4AAQ'))
        self.assertTrue(_has_image_payload('https://example.com/plate.jpg'))

    @patch('app.jusprin.plate_analysis_llm_module.analyse_plate_step.instructor.from_openai')
    def test_all_empty_data_urls_return_friendly_message_without_llm_call(self, mock_from_openai):
        chat = self._base_chat(['data:image/jpeg;base64,', 'data:image/png;base64,   '])
        result = analyse_plate_step(chat, openai_client=MagicMock())
        mock_from_openai.assert_not_called()
        self.assertEqual(result['message']['role'], 'assistant')
        self.assertIn('arrived empty', str(result['message']['content']))

    @patch('app.jusprin.plate_analysis_llm_module.analyse_plate_step.instructor.from_openai')
    def test_mixed_images_drop_empty_data_urls_before_llm_call(self, mock_from_openai):
        fake_client = MagicMock()
        fake_client.chat.completions.create.return_value = PlateAnalysisResponseModel(
            model_analysis='Looks like a calibration cube.',
            printing_strategy='Use 0.2mm layers.',
        )
        mock_from_openai.return_value = fake_client

        valid_img = 'data:image/jpeg;base64,/9j/4AAQSkZJRg=='
        chat = self._base_chat(['data:image/jpeg;base64,', valid_img, ''])
        result = analyse_plate_step(chat, openai_client=MagicMock())

        self.assertEqual(result['message']['content'], 'Looks like a calibration cube.')
        self.assertEqual(result['message']['suggested_printing_method'], 'Use 0.2mm layers.')
        sent_messages = fake_client.chat.completions.create.call_args.kwargs['messages']
        user_content = sent_messages[1]['content']
        self.assertEqual(len(user_content), 1)
        self.assertEqual(user_content[0]['image_url']['url'], valid_img)


if __name__ == '__main__':
    unittest.main()
