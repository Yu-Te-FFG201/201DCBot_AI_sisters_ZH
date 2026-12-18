"""Validate one Gemini output and expose bounded learning proposals."""
from __future__ import annotations
import json
from bot.services.chat_types import EventRequest
from bot.services.chat_text import eligible_watch_profile_text
from bot.services.chat_config import WATCH_PROFILES, SPEAKER_HEADER, CHAT_BUBBLE_SEPARATOR
from bot.services.gemini_output import GeminiEmptyResponse, GeminiInvalidResponse
from bot.services.gemini_request import PreparedGeneration
from bot.services.chat_mood import SPEECH_TEMPOS


class GeminiResponseDecoder:
    def __init__(self, outputs):
        self.outputs = outputs

    def decode(self, payload: dict, request_id: int, prepared: PreparedGeneration,
               event_request: EventRequest | None = None) -> str:
        learn_event = prepared.learn_event
        classify_profile = prepared.classify_profile
        learn_memory = prepared.learn_memory
        learn_experience = prepared.learn_experience
        consolidate_memory = prepared.consolidate_memory
        candidates = payload.get("candidates") or []
        if not isinstance(candidates,list) or (candidates and not isinstance(candidates[0],dict)):
            self.outputs.record(request_id,'invalid',payload,'schema')
            raise GeminiInvalidResponse('Invalid candidates')
        if not candidates:
            self.outputs.record(request_id,'empty',payload,'no_candidates')
            raise GeminiEmptyResponse('no_candidates')
        content = candidates[0].get('content') or {}
        parts = content.get('parts',[]) if isinstance(content,dict) else None
        if not isinstance(parts,list) or any(not isinstance(p,dict) or ('text' in p and not isinstance(p['text'],str)) for p in parts):
            self.outputs.record(request_id,'invalid',payload,'schema')
            raise GeminiInvalidResponse('Invalid response parts')
        answer = "".join(
            part.get("text", "") for part in parts if not part.get("thought")
        ).strip()
        if not answer:
            self.outputs.record(request_id,'empty',payload,'no_text')
            raise GeminiEmptyResponse('no_text')
        if answer and event_request is not None and (learn_event or classify_profile or learn_memory
                                                     or prepared.sibling_consultation or getattr(prepared,"food_image_dialogue",False)):
            try:
                structured = json.loads(answer)
            except ValueError as exc:
                self.outputs.record(request_id,'invalid',payload,'json')
                raise GeminiInvalidResponse('Invalid structured JSON') from exc
            if not isinstance(structured, dict) or not isinstance(structured.get("reply"), str):
                self.outputs.record(request_id,'invalid',payload,'schema')
                raise GeminiInvalidResponse("Invalid Gemini structured response")
            if not structured['reply'].strip():
                self.outputs.record(request_id,'empty',payload,'empty_reply')
                raise GeminiEmptyResponse('empty_reply')
            if getattr(prepared,"food_image_dialogue",False):
                observation=structured.get('observation')
                if not isinstance(observation,str) or len(observation)>240:
                    self.outputs.record(request_id,'invalid',payload,'schema')
                    raise GeminiInvalidResponse('Invalid food observation')
                event_request.food_image_observation=observation.strip()
            event_request.sibling_consultation = None
            if (prepared.sibling_consultation
                    and getattr(event_request, 'sibling_consultation_enabled', False)):
                consultation = structured.get('sibling_consultation')
                question = consultation.get('question') if isinstance(consultation, dict) else None
                if isinstance(question, str) and 0 < len(question.strip()) <= 240:
                    # Only retain the bounded proposal, never arbitrary fields.
                    if question.strip() not in structured['reply']:
                        event_request.sibling_consultation = {'question': question.strip()}
            if classify_profile:
                profile = structured.get("watch_profile")
                evidence = structured.get("watch_evidence")
                if (
                    isinstance(profile, str) and profile in WATCH_PROFILES
                    and isinstance(evidence, str) and evidence.strip()
                    and evidence.strip() in event_request.source_text
                    and eligible_watch_profile_text(event_request.source_text)
                ):
                    event_request.requested_profile = profile
            if learn_event and event_request.requested_profile is None:
                mutations = structured.get("events")
                if isinstance(mutations, list):
                    event_request.mutations = [item for item in mutations[:2] if isinstance(item, dict)]
                episode_id = structured.get("episode_event_id")
                if type(episode_id) is int and episode_id > 0:
                    event_request.episode_event_id = episode_id
            if learn_memory and event_request.requested_profile is None:
                event_request.persona_learning = True
                event_request.persona_update = structured.get("persona_update")
                tone = structured.get("tone_update")
                event_request.tone_update = tone[:2] if isinstance(tone, list) else None
                event_request.relationship_update = structured.get("relationship_update")
                if consolidate_memory:
                    event_request.consolidation_update=structured.get('long_memory_consolidation')
                if learn_experience:
                    event_request.experience_update = structured.get('experience_update')
                updates = structured.get("memories")
                if isinstance(updates, list):
                    event_request.memory_updates = [item for item in updates[:4] if isinstance(item, dict)]
            answer = structured["reply"].strip()
        answer = SPEAKER_HEADER.sub("", answer, count=1).lstrip()
        if not answer.replace(CHAT_BUBBLE_SEPARATOR, "").strip():
            self.outputs.record(request_id,'empty',payload,'empty_cleaned')
            raise GeminiEmptyResponse('empty_cleaned')
        if (event_request is not None and getattr(prepared, 'learn_mood', False)
                and event_request.requested_profile is None and answer.upper().rstrip('.。') != 'SKIP'):
            event_request.mood_update = structured.get('mood_update')
            style = structured.get('speech_style')
            if isinstance(style, str) and style in SPEECH_TEMPOS:
                event_request.speech_style = style
            sticker = structured.get('mood_sticker_id')
            if isinstance(sticker, str) and any(item['id'] == sticker for item in event_request.mood_stickers):
                event_request.mood_sticker_id = sticker
        self.outputs.record(request_id,'skip' if answer.upper().rstrip('.。')=='SKIP' else 'answer',payload)
        return answer

