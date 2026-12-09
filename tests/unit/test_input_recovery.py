from data_collect_dag.input_recovery import InputClocks


def test_inputs_join_new_epoch_only_after_rolling_back():
    clocks = InputClocks()
    assert clocks.update("a", 100, 0) == (False, True)
    assert clocks.update("b", 100, 0) == (False, True)
    assert clocks.update("a", 5, 0.1) == (True, True)
    assert clocks.update("b", 101, 0.2) == (False, False)
    assert clocks.update("b", 6, 0.3) == (False, True)
    assert clocks.epoch == 1
