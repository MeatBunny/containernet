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
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits = {0};
    STARTUPINFOEXW startup = {0};
    PROCESS_INFORMATION process;
    SIZE_T size = 0;
    DWORD millis, code;
    HANDLE job;
    wchar_t *end;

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
                                 &limits, sizeof(limits)))
        return failure("SetInformationJobObject");

    /* Assign at creation so even the first child is inside the job. */
    InitializeProcThreadAttributeList(NULL, 1, 0, &size);
    startup.lpAttributeList = malloc(size);
    if (!startup.lpAttributeList) {
        fputs("cnet-timeout: out of memory\n", stderr);
        return 125;
    }
    if (!InitializeProcThreadAttributeList(startup.lpAttributeList, 1, 0, &size) ||
        !UpdateProcThreadAttribute(startup.lpAttributeList, 0,
                                   PROC_THREAD_ATTRIBUTE_JOB_LIST,
                                   &job, sizeof(job), NULL, NULL))
        return failure("job assignment");

    startup.StartupInfo.cb = sizeof(startup);
    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    startup.StartupInfo.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
    startup.StartupInfo.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
    startup.StartupInfo.hStdError = GetStdHandle(STD_ERROR_HANDLE);
    if (!CreateProcessW(NULL, argv[2], NULL, NULL, TRUE, EXTENDED_STARTUPINFO_PRESENT,
                        NULL, NULL, &startup.StartupInfo, &process))
        return failure("CreateProcess");
    DeleteProcThreadAttributeList(startup.lpAttributeList);
    free(startup.lpAttributeList);
    CloseHandle(process.hThread);

    switch (WaitForSingleObject(process.hProcess, millis)) {
    case WAIT_OBJECT_0:
        if (!GetExitCodeProcess(process.hProcess, &code))
            return failure("GetExitCodeProcess");
        break;
    case WAIT_TIMEOUT:
        code = 124;
        break;
    default:
        return failure("WaitForSingleObject");
    }
    CloseHandle(process.hProcess);
    CloseHandle(job);
    return (int)code;
}
