#include <windows.h>
#include <wchar.h>

static int launch_error(const wchar_t *message)
{
    MessageBoxW(NULL, message, L"UPSIDE Plan Studio", MB_OK | MB_ICONERROR);
    return 1;
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, PWSTR args, int show)
{
    wchar_t folder[32768], python[32768], command[32768];
    const DWORD size = sizeof(folder) / sizeof(*folder);
    DWORD written = GetModuleFileNameW(NULL, folder, size);
    if (!written || written >= size)
        return launch_error(L"Could not find the portable application folder.");

    wchar_t *slash = wcsrchr(folder, L'\\');
    if (!slash)
        return launch_error(L"Could not find the portable application folder.");
    *slash = L'\0';

    if (swprintf(python, size, L"%ls\\runtime\\pythonw.exe", folder) < 0 ||
        swprintf(command, size, L"\"%ls\" -I -B -X utf8 \"%ls\\start.py\"", python, folder) < 0)
        return launch_error(L"The portable application path is too long.");

    FILETIME started;
    ULARGE_INTEGER since_windows_epoch;
    wchar_t milliseconds[24];
    GetSystemTimeAsFileTime(&started);
    since_windows_epoch.LowPart = started.dwLowDateTime;
    since_windows_epoch.HighPart = started.dwHighDateTime;
    swprintf(milliseconds, sizeof(milliseconds) / sizeof(*milliseconds), L"%llu",
             (since_windows_epoch.QuadPart - 116444736000000000ULL) / 10000ULL);
    SetEnvironmentVariableW(L"PLANSTUDIO_LAUNCH_UNIX_MS", milliseconds);

    STARTUPINFOW startup = {0};
    PROCESS_INFORMATION process = {0};
    startup.cb = sizeof(startup);
    if (!CreateProcessW(python, command, NULL, NULL, FALSE, 0,
                        NULL, folder, &startup, &process))
        return launch_error(L"Could not start Plan Studio. Extract the entire ZIP into one folder.");
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    return 0;
}
