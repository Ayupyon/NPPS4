"""Reusable synthetic song records for overlay compiler and API tests."""

CHART = "Example.json"
ASSET = "assets/image/live/example.png"
NOTE = {
    "timing_sec": 1.0,
    "notes_attribute": 1,
    "notes_level": 1,
    "effect": 1,
    "effect_value": 0.0,
    "position": 5,
}


def track(track_id: int | None, setting_id: int | None, difficulty_id: int | None, mode: str = "normal") -> dict:
    document = {
        "live_track_id": track_id,
        "origin": "official" if track_id == 1 else "custom",
        "enabled": True,
        "archived": False,
        "name": f"Song {track_id}",
        "name_en": "English",
        "name_kana": "サンプル",
        "name_kana_en": "Kana Match",
        "member_category": 1 if track_id == 1 else 2,
        "member_tag_id": 1,
        "unit_type_id": None,
        "live_time": 120,
        "title_asset": "assets/image/live/title/example.png",
        "sound_asset": "assets/sound/example.mp3",
        "asset_overrides": {},
        "settings": [
            {
                "live_setting_id": setting_id,
                "live_track_id": track_id,
                "difficulty": 1,
                "stage_level": 1,
                "attribute_icon_id": 1 if track_id == 1 else 2,
                "live_icon_asset": ASSET,
                "asset_background_id": 1,
                "notes_setting_asset": CHART,
                "c_rank_score": 100,
                "b_rank_score": 200,
                "a_rank_score": 300,
                "s_rank_score": 400,
                "c_rank_combo": 0,
                "b_rank_combo": 0,
                "a_rank_combo": 1,
                "s_rank_combo": 1,
                "ac_flag": 0,
                "swing_flag": 0,
                "lane_count": 9,
                "entries": [
                    {
                        "mode": mode,
                        "live_difficulty_id": difficulty_id,
                        "live_setting_id": setting_id,
                        "enabled": True,
                        "capital_type": 1,
                        "capital_value": 5,
                        "c_rank_complete": 1,
                        "b_rank_complete": 5,
                        "a_rank_complete": 15,
                        "s_rank_complete": 30,
                        "goal_rewards": [],
                    }
                ],
            }
        ],
    }
    entry = document["settings"][0]["entries"][0]
    if mode == "normal":
        entry["default_unlocked_flag"] = 1
    else:
        entry.update(exclude_clear_count_flag=0, exclude_effort_point_flag=0, exclude_live_bonus_flag=0)
    return document
