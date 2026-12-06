# Извлечение данных из установленного Huawei Health

Цель: ежедневное получение собственных данных, включая время взвешивания,
сегментный состав тела, сон и тренировки, с сохранением Huawei Health.
Наличие всех этих данных в конкретной базе или API пока не подтверждено.
Утверждения из предыдущего диалога о сторонних драйверах не используются
как доказательство устройства текущего приложения.

## Подготовлено на компьютере

- ADB доступен в PATH; Java 17 установлена.
- JADX 1.5.6 находится в `tmp/reverse-tools/jadx/` (локальный инструмент).
- `tools/collect_health_apk.py` копирует все APK установленного пакета,
  сохраняет SHA-256, версию, ABI, список DEX и native-библиотек.
- Снимки и результаты анализа находятся в исключённой из Git папке `tmp/`.

## Что нужно с телефона

Подключить телефон по USB, включить отладку по USB в настройках разработчика
и подтвердить доступ этому компьютеру на экране. Для копирования APK root
не нужен. Не удалять приложение и не сбрасывать телефон или устройства.

```powershell
adb devices -l
uv run python tools/collect_health_apk.py
# Если устройств несколько:
uv run python tools/collect_health_apk.py --serial SERIAL
```

Скрипт не читает приватную базу и не меняет приложение. APK обычно не содержит
пользовательскую историю; её наличие не следует из успешного копирования APK.

## Статический анализ после получения снимка

```powershell
$captureDir = 'tmp/health-reverse/ИМЯ_СНИМКА'
$apkFiles = @(Get-ChildItem -LiteralPath $captureDir -Filter '*.apk' | ForEach-Object FullName)
$env:JADX_OPTS = '-Xmx8g'
& 'tmp/reverse-tools/jadx/bin/jadx.bat' -j 4 -d "$captureDir/decompiled" @apkFiles
rg -n -i 'sqlcipher|SQLiteOpenHelper|RoomDatabase|bodyfat|bodyweight|impedance|hagrid|WEIGHT_BODYFAT' "$captureDir/decompiled"
```

JADX может завершиться с ошибками декомпиляции отдельных методов; это не
доказывает отсутствие нужной логики. Фиксируем ошибки и при необходимости
переходим к DEX/smali или JNI/native-коду.

Для каждого найденного потока фиксируем класс, метод, таблицу/структуру,
единицы, время, идентификатор записи и путь от синхронизации до отображения.
Сначала модели веса и состава тела, затем схема базы, далее сон и тренировки.
Найденные константы нельзя считать ключами шифрования без проверки вызовов.

## Следующий этап

После статического анализа выбираем конкретный метод для наблюдения в
авторизованном приложении. Для стандартного frida-server нужна отдельная
среда с root. Перепаковка через Frida Gadget меняет подпись и может нарушить
авторизацию, поэтому её пригодность проверяем отдельно. Сначала определяем
модель телефона и наличие тестового устройства, затем выбираем среду.

Данные проверяем по известному измерению: время, вес, сегментные показатели
сравниваем с экраном приложения. Сырые записи сохраняем локально без
публикации токенов или ключей. Автоматический экспорт подключаем только
после проверки полноты и повторяемости извлечения.

Источники инструментов: [JADX](https://github.com/skylot/jadx),
[Frida для Android](https://frida.re/docs/android/).

## Локальный захват после подготовки среды

Frida установлен отдельно через `uv tool install frida-tools`, не в
зависимости основного импортёра. Сервер 17.23.3 для Android x86_64 находится
в `tmp/reverse-tools/frida-server`; он предназначен для эмулятора, не ARM-телефона.

```powershell
frida-ls-devices
adb -s emulator-5680 forward tcp:27043 tcp:27042
adb -s emulator-5680 shell pidof com.huawei.health
& 'D:/System/Users/sirne/AppData/Roaming/uv/tools/frida-tools/Scripts/python.exe' tools/capture_health_runtime.py --remote 127.0.0.1:27043 --pid PID --output tmp/health-reverse/weight-observations.jsonl
```

Заменить PID фактическим PID процесса интерфейса. Сначала должен работать
Frida server в тестовой среде. Наличие ADB не даёт возможности attach.
Запись через Python включает Java bridge из установленного frida-tools,
поскольку Frida 17 не включает его в bare Script runtime.
Запуск требует открытого Huawei Health; после attach открыть историю веса.
JSONL содержит личные данные и хранится в исключённом из Git `tmp/`.
Событие `hook_ready` подтверждает установку хука, `weight_record` — чтение
записи. Получение полной истории и расписание проверяются отдельно.

Подробные находки: [HEALTH_16_1_3_320_FINDINGS.md](HEALTH_16_1_3_320_FINDINGS.md).

Лаборатория создана с образом `system-images;android-30;google_apis;x86_64`.
Для повторного запуска после остановки:

```powershell
& 'tmp/reverse-tools/android-sdk/emulator/emulator.exe' -avd HuaweiHealthLab -sysdir 'C:/caches/Android/SDK/system-images/android-30/google_apis/x86_64' -ports 5680,5681 -no-audio -no-snapshot -gpu software
# В другом терминале, когда Android загрузится:
adb connect 127.0.0.1:5681
adb -s emulator-5680 root
adb -s emulator-5680 shell '/data/local/tmp/frida-server -D'
```

Порты 5680/5681 выбраны из-за резервирования Windows стандартного диапазона
портов эмуляторов. Существующий AVD Pixel_9 не изменялся.
