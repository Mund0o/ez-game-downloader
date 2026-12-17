/* A Windows program that exercises Wine's XInput entry point, without a real pad.
 * GE exposes a virtual first slot for Castlevania. Slot four stays disconnected. */
#include <windows.h>

typedef DWORD (WINAPI *audio_fn)(DWORD, WCHAR *, UINT *, WCHAR *, UINT *);
void start(void)
{
    HMODULE dll = LoadLibraryA("xinput1_4.dll");
    audio_fn audio = (audio_fn)GetProcAddress(dll, "XInputGetAudioDeviceIds");
    WCHAR output[2] = {42, 42}, input[2] = {42, 42};
    UINT n = 2, m = 2;
    HANDLE marker;
    if (!audio) ExitProcess(10);
    if (audio(4, NULL, NULL, NULL, NULL) != ERROR_BAD_ARGUMENTS) ExitProcess(11);
    if (audio(3, NULL, NULL, NULL, NULL) != ERROR_DEVICE_NOT_CONNECTED) ExitProcess(12);
    if (audio(0, output, &n, input, &m) || n || m || *output || *input) ExitProcess(13);
    if (output[1] != 42 || input[1] != 42) ExitProcess(14);
    if (audio(0, NULL, &n, NULL, &m) || n || m) ExitProcess(15);
    marker = CreateFileA("Z:\\tmp\\audio-ok", GENERIC_WRITE, 0, NULL, CREATE_NEW, 0, NULL);
    if (marker == INVALID_HANDLE_VALUE) ExitProcess(16);
    CloseHandle(marker);
    ExitProcess(0);
}
