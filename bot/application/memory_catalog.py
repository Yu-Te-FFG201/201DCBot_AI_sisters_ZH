"""Allowlisted inspection tables and navigation categories."""
TABLES = {
    'food_image_discussions': '圖片姊妹對談（美食／照片／梗）',
    'twin_idle_turns': '姊妹對談起頭輪替',
    'twin_idle_discussions': '姊妹安靜時段對談紀錄',
    'chat_relationship_growth': '好感度非線性升分進度',
    'chat_relationship_signals': '好感度提案及略過原因',
    'chat_assets': '靜態貼圖語意庫與待辦',
    'chat_asset_meanings': '有來源的群內貼圖用法',
    'chat_provider_modes': '頻道模型切換',
    'llm_provider_requests': '備援模型逐次用量（無金鑰）',
    'deepseek_fallback_state': 'DeepSeek 故障冷卻（無金鑰）',
    'chat_person_identities': '人物介紹與稱呼更正',
    'chat_memory_consolidations': '跨日記憶整理成長期的紀錄',
    'chat_memory_consolidation_sources': '長期整理的真人原文證據',
    'chat_memory_consolidation_blocks': '避免舊內容重新寫回的忘記標記',
    'semantic_memory_documents': '跨日語意記憶片段', 'semantic_memory_sources': '跨日記憶來源',
    'semantic_memory_vectors': '本機持久向量', 'semantic_memory_scopes': '清除版本與回填界線',
    'shared_experience_interactions': '互動經過與後續反應（暫定解讀）',
    'shared_experiences': '有來源的共同經歷', 'shared_experience_sources': '共同經歷原文證據',
    'shared_experience_versions': '共同經歷版本', 'chat_status_replies': '錯誤回覆與待答問題',
    'gemini_key_state': '金鑰故障與冷卻（不含金鑰）',
    'gemini_key_groups': '專案群組冷卻', 'gemini_key_requests': '金鑰請求結果（不含金鑰）',
    'chat_memories': '長期記憶', 'chat_memory_metadata': '記憶優先級與期限',
    'chat_turns': '短期對話快照', 'chat_events': '共享事件',
    'chat_event_changes': '事件進展與 Episode', 'chat_event_sources': '事件來源頻道',
    'chat_event_aliases': '事件合併對照', 'chat_event_message_links': '事件訊息關聯',
    'chat_relationships': '好感度', 'chat_relationship_changes': '好感度變動',
    'chat_familiarity': '接觸日誌', 'adaptive_persona': '長期性格',
    'adaptive_persona_tones': '個人情境語氣', 'adaptive_persona_signals': '性格反應訊號',
    'adaptive_persona_changes': '性格變動', 'adaptive_persona_promotions': '性格變動依據',
    'chat_mood': '角色心情（最後保存狀態）', 'chat_mood_history': '心情事件與變化歷史',
    'watched_channels': '監看頻道', 'watch_profiles': '頻道模式',
    'speech_mutes': '朗讀靜音', 'requests': 'Gemini 用量',
    'chat_bot_contacts': 'Bot 接觸與限流', 'chat_memory_versions': '記憶版本',
    'chat_feature_seeds': '功能初始化',
}
# Navigation only: every inspectable table belongs to one category.
CATEGORIES = (
    dict(key='memory', label='對話與記憶', description='短期對話、長期記憶、跨日搜尋，以及記憶整理與遺忘。', tables=(
        'chat_memories', 'chat_memory_metadata', 'chat_turns', 'chat_memory_versions',
        'semantic_memory_documents', 'semantic_memory_sources', 'semantic_memory_vectors', 'semantic_memory_scopes',
        'chat_memory_consolidations', 'chat_memory_consolidation_sources', 'chat_memory_consolidation_blocks')),
    dict(key='events', label='事件與共同經歷', description='活動安排、事件進展、共同經歷及其原文來源。', tables=(
        'chat_events', 'chat_event_changes', 'chat_event_sources', 'chat_event_aliases', 'chat_event_message_links',
        'shared_experiences', 'shared_experience_interactions', 'shared_experience_sources', 'shared_experience_versions')),
    dict(key='people', label='人物與關係', description='人物稱呼、接觸日誌、好感度與每次變動的依據。', tables=(
        'chat_person_identities', 'chat_familiarity', 'chat_relationships', 'chat_relationship_changes',
        'chat_relationship_growth', 'chat_relationship_signals')),
    dict(key='persona', label='性格、語氣與心情', description='長期性格、個人語氣、角色當下心情及其歷史。', tables=(
        'adaptive_persona', 'adaptive_persona_tones', 'adaptive_persona_signals',
        'adaptive_persona_changes', 'adaptive_persona_promotions', 'chat_mood', 'chat_mood_history')),
    dict(key='stickers', label='貼圖理解', description='401 與 2501 共用的靜態貼圖語意與群內用法。', tables=(
        'chat_assets', 'chat_asset_meanings')),
    dict(key='conversation', label='主動接話', description='頻道監看、姊妹對談、朗讀與其他 Bot 的互動限制。', tables=(
        'watched_channels', 'watch_profiles', 'twin_idle_discussions', 'twin_idle_turns',
        'food_image_discussions', 'speech_mutes', 'chat_bot_contacts')),
    dict(key='system', label='模型與系統', description='API 用量、模型路由、故障冷卻與系統狀態；不含金鑰。', tables=(
        'requests', 'llm_provider_requests', 'chat_provider_modes', 'gemini_key_requests',
        'gemini_key_state', 'gemini_key_groups', 'deepseek_fallback_state', 'chat_status_replies', 'chat_feature_seeds')),
)
TABLE_CATEGORIES = {table: category['key'] for category in CATEGORIES for table in category['tables']}
