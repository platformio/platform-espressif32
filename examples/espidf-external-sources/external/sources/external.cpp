#include <ArduinoJson.h>

int external_value() {
    JsonDocument document;
    document["value"] = 42;
    return document["value"].as<int>();
}
