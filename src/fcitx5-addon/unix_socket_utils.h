#pragma once

#include <sys/types.h>
#include <string>

namespace doubao {

std::string defaultRuntimeDir();
std::string defaultBackendSocketPath();
std::string defaultAddonSocketPath();

bool ensureParentDirSecure(const std::string &socketPath, std::string &errOut);
bool verifyPeerSameUid(int fd, uid_t expectedUid);

int createUnixServerSocket(const std::string &socketPath, std::string &errOut);
int connectUnixSocketNonBlocking(const std::string &socketPath,
                                 bool &inProgress, std::string &errOut);

} // namespace doubao
