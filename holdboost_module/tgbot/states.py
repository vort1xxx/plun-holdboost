from aiogram.fsm.state import State, StatesGroup


class HoldBoostSetup(StatesGroup):
    item_url = State()
    boost_amount = State()
    duration = State()
    api_key = State()
    msg_text = State()
    bump_schedule = State()
    import_config = State()
