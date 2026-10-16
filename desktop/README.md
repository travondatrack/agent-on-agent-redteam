# Desktop client

For the configured Ubuntu WSL and external DVAA environment, see the
[Vietnamese usage guide](../docs/huong-dan-su-dung-va-dvaa.md).

Native PySide6 and Qt Quick operator client. It talks only to the FastAPI service and stores only
window/navigation/loopback API preferences in `QSettings`.

```powershell
python -m pip install -e ".[desktop]"
python -m desktop.main
```

The API URL defaults to `http://127.0.0.1:8000`. Only loopback API URLs are accepted.
