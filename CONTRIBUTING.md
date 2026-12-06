# Contributing

Thanks for contributing!

## License of contributions (important)
By submitting a contribution (pull request, patch, etc.), you agree that:

1) Your contribution is licensed under **AGPL-3.0-or-later**; AND  
2) You grant the project maintainer (denov) a perpetual, worldwide, royalty-free
   right to use, modify, sublicense, and relicense your contribution under
   different terms, including a commercial license.

If you do not agree, please do not submit a contribution.

## Developer Certificate of Origin
You certify that you have the right to submit the work under the terms above.

## Development

Write a test that fails without the change, then make it pass, keeping the code simple. The fake
devices in `tests/fake_pump.py` and `tests/fake_light.py` follow the firmware rules found on the
real pump and light; when a device behaves differently, change the fake to match first.

Use **Python 3.14**.

```sh
uv venv --python 3.14 .venv && source .venv/bin/activate   # or: python3.14 -m venv .venv
pip install -r requirements_test.txt ruff
ruff check .            # lint
python -m pytest        # tests
```

`tools/jecod_cli.py` talks to devices through an ESPHome proxy without Home Assistant (`pip install bleak-esphome habluetooth`). It's useful for trying a new device or firmware.
