/* Run one Windows guest command and bound the lifetime of its process tree. */
#define _WIN32_WINNT 0x0A00
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <wchar.h>

static int failure(const char *operation)
{
    fprintf(stderr, "cnet-timeout: %s failed (Windows error %lu)\n",
            operation, GetLastError());
    return 125;
}

int wmain(int argc, wchar_t **argv)
{
    static const DWORD streams[] = { STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE };
    static const char *const names[] = { "input", "output", "error" };
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits = {0};
    STARTUPINFOEXW startup = {0};
    PROCESS_INFORMATION process = {0};
    HANDLE standard[3], handles[3], job = NULL;
    SIZE_T size = 0;
    DWORD millis, code, count = 0, i, j;
    wchar_t *end;
    int attributes = 0, status = 125;

    if (argc != 3 || argv[1][0] < L'0' || argv[1][0] > L'9' ||
        !(millis = wcstoul(argv[1], &end, 10)) || *end || millis == INFINITE) {
        fputs("usage: cnet-timeout.exe MILLISECONDS COMMAND_LINE\n", stderr);
        return 125;
    }

    job = CreateJobObjectW(NULL, NULL);
    if (!job)
        return failure("CreateJobObject");
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    if (!SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                 &limits, sizeof(limits))) {
        status = failure("SetInformationJobObject");
        goto done;
    }

    for (i = 0; i < 3; i++) {
        standard[i] = GetStdHandle(streams[i]);
        if (!standard[i]) {
            fprintf(stderr, "cnet-timeout: missing standard %s handle\n", names[i]);
            goto done;
        }
        if (standard[i] == INVALID_HANDLE_VALUE) {
            status = failure("GetStdHandle");
            goto done;
        }
        for (j = 0; j < count; j++)
            if (handles[j] == standard[i])
                break;
        if (j == count)
            handles[count++] = standard[i];
    }
    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    startup.StartupInfo.hStdInput = standard[0];
    startup.StartupInfo.hStdOutput = standard[1];
    startup.StartupInfo.hStdError = standard[2];

    /* Assign at creation so even the first child is inside the job. */
    if (!InitializeProcThreadAttributeList(NULL, 2, 0, &size) &&
        GetLastError() != ERROR_INSUFFICIENT_BUFFER) {
        status = failure("InitializeProcThreadAttributeList");
        goto done;
    }
    startup.lpAttributeList = malloc(size);
    if (!startup.lpAttributeList) {
        fputs("cnet-timeout: out of memory\n", stderr);
        goto done;
    }
    if (!InitializeProcThreadAttributeList(startup.lpAttributeList, 2, 0, &size)) {
        status = failure("InitializeProcThreadAttributeList");
        goto done;
    }
    attributes = 1;
    if (!UpdateProcThreadAttribute(startup.lpAttributeList, 0,
                                   PROC_THREAD_ATTRIBUTE_JOB_LIST,
                                   &job, sizeof(job), NULL, NULL)) {
        status = failure("UpdateProcThreadAttribute(JOB_LIST)");
        goto done;
    }
    if (!UpdateProcThreadAttribute(startup.lpAttributeList, 0,
                                   PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                   handles, count * sizeof(handles[0]),
                                   NULL, NULL)) {
        status = failure("UpdateProcThreadAttribute(HANDLE_LIST)");
        goto done;
    }

    startup.StartupInfo.cb = sizeof(startup);
    if (!CreateProcessW(NULL, argv[2], NULL, NULL, TRUE,
                        EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW,
                        NULL, NULL, &startup.StartupInfo, &process)) {
        status = failure("CreateProcess");
        goto done;
    }
    CloseHandle(process.hThread);
    process.hThread = NULL;

    switch (WaitForSingleObject(process.hProcess, millis)) {
    case WAIT_OBJECT_0:
        if (!GetExitCodeProcess(process.hProcess, &code)) {
            status = failure("GetExitCodeProcess");
            goto done;
        }
        status = (int)code;
        break;
    case WAIT_TIMEOUT:
        status = 124;
        break;
    default:
        status = failure("WaitForSingleObject");
        goto done;
    }

done:
    if (attributes)
        DeleteProcThreadAttributeList(startup.lpAttributeList);
    free(startup.lpAttributeList);
    if (process.hProcess)
        CloseHandle(process.hProcess);
    if (job)
        CloseHandle(job);
    return status;
}
