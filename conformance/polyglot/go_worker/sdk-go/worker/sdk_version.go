package worker

import (
	"runtime/debug"
	"strings"
	"sync"
)

const (
	sdkModulePath       = "go.durable-workflow.com/sdk"
	sdkRegistrationName = "durable-workflow-go/"
	// The Server stores at most 64 characters.
	maxSDKVersionLength = 64
)

// sdkVersion is the SDK identity sent with each worker registration, such as
// durable-workflow-go/1.1.0. The version comes from the binary's module
// information. A development build of the SDK itself, or a binary built
// without module information, reports 1.27.0.
var sdkVersion = sync.OnceValue(func() string {
	info, _ := debug.ReadBuildInfo()
	return sdkRegistrationVersion(info)
})

func sdkRegistrationVersion(info *debug.BuildInfo) string {
	var version string
	if info != nil {
		if info.Main.Path == sdkModulePath {
			version = info.Main.Version
		}
		for _, module := range info.Deps {
			if module.Path != sdkModulePath {
				continue
			}
			version = module.Version
			if module.Replace != nil {
				version = module.Replace.Version
			}
		}
	}
	version = strings.TrimPrefix(version, "v")
	identity := sdkRegistrationName + version
	if version == "" || version == "(devel)" || len(identity) > maxSDKVersionLength {
		return sdkRegistrationName + "1.27.0"
	}
	return identity
}
