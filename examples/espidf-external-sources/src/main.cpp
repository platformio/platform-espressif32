#include <ArduinoJson.h>

int external_value();

extern "C" void app_main() {
    JsonDocument document;
    document["value"] = external_value();
}
