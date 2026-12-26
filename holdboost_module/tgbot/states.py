from aiogram.fsm.state import State, StatesGroup


class HoldBoostSetup(StatesGroup):
    item_url = State()
    boost_amount = State()
    duration = State()
    binding_list = State()
    binding_detail = State()
    binding_delete = State()
    guard_list = State()
    guard_detail = State()
    api_key = State()
    msg_text = State()
    bump_schedule = State()
    import_config = State()
