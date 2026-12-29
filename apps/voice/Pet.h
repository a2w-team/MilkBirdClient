#include <stdbool.h>
#include <stdint.h>
int32_t milkbird_run(void (*event)(int32_t));
intptr_t milkbird_pet_window_number(void);
void milkbird_show(const char *text, bool listening, bool success);
