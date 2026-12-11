#import <Cocoa/Cocoa.h>
#import <Sparkle/Sparkle.h>

// The spike's log: every launch appends its version, so the relaunch
// into v1.1 is the proof the in-place update landed.
static NSString *logPath = @"/tmp/sparkle-spike/launched.log";

static void appendLine(NSString *line) {
    NSFileHandle *handle =
        [NSFileHandle fileHandleForWritingAtPath:logPath];
    if (!handle) {
        [[NSFileManager defaultManager] createFileAtPath:logPath
                                                contents:nil
                                              attributes:nil];
        handle = [NSFileHandle fileHandleForWritingAtPath:logPath];
    }
    [handle seekToEndOfFile];
    [handle writeData:[line dataUsingEncoding:NSUTF8StringEncoding]];
    [handle writeData:[@"\n" dataUsingEncoding:NSUTF8StringEncoding]];
    [handle closeFile];
}

// The driver that answers every ask the standard sheet would: the
// permission question, the found-update sheet's Install button, and
// the installation notices. Automated where a user would click.
@interface AutoDriver : NSObject <SPUUserDriver>
@end

@implementation AutoDriver

- (void)showUpdatePermissionRequest:(SPUUpdatePermissionRequest *)request
                              reply:(void (^)(SUUpdatePermissionResponse *
                                              ))reply {
    appendLine(@"permission asked — automatic checks yes");
    reply([[SUUpdatePermissionResponse alloc]
        initWithAutomaticUpdateChecks:YES
                    sendSystemProfile:NO]);
}

- (void)showUserInitiatedUpdateCheckWithCancellation:(void (^)(void))cancellation {
    appendLine(@"user-initiated check started");
}

- (void)showUpdateFoundWithAppcastItem:(SUAppcastItem *)item
                                 state:(SPUUserUpdateState *)state
                                 reply:(void (^)(SPUUserUpdateChoice))reply {
    appendLine(
        [NSString stringWithFormat:@"update found: %@ — auto-reply install",
            [item versionString]]);
    reply(SPUUserUpdateChoiceInstall);
}

- (void)showUpdateReleaseNotesWithDownloadData:(SPUDownloadData *)downloadData {}
- (void)showUpdateReleaseNotesFailedToDownloadWithError:(NSError *)error {}

- (void)showUpdateNotFoundWithError:(NSError *)error
                     acknowledgement:(void (^)(void))acknowledgement {
    appendLine([NSString stringWithFormat:@"no update found: %@",
        error.localizedDescription]);
    acknowledgement();
}

- (void)showUpdaterError:(NSError *)error
        acknowledgement:(void (^)(void))acknowledgement {
    appendLine([NSString stringWithFormat:@"updater error: %@",
        error.localizedDescription]);
    acknowledgement();
}

- (void)showDownloadInitiatedWithCancellation:(void (^)(void))cancellation {}
- (void)showDownloadDidReceiveExpectedContentLength:(uint64_t)length {}
- (void)showDownloadDidReceiveDataOfLength:(uint64_t)length {}

- (void)showDownloadDidStartExtractingUpdate {
    appendLine(@"download finished, extraction started");
}

- (void)showExtractionReceivedProgress:(double)progress {}

- (void)showReadyToInstallAndRelaunch:(void (^)(SPUUserUpdateChoice))reply {
    appendLine(@"ready to install and relaunch — auto-reply install");
    reply(SPUUserUpdateChoiceInstall);
}

- (void)showInstallingUpdateWithApplicationTerminated:(BOOL)terminated
                         retryTerminatingApplication:(void (^)(void))retry {
    appendLine([NSString
        stringWithFormat:@"installing (application terminated: %d)", terminated]);
}

- (void)showUpdateInstalledAndRelaunched:(BOOL)relaunched
                          acknowledgement:(void (^)(void))acknowledgement {
    appendLine([NSString
        stringWithFormat:@"installed and relaunched: %d", relaunched]);
    acknowledgement();
}

- (void)dismissUpdateInstallation {
    appendLine(@"installation dismissed");
}

@end

@interface AppDelegate : NSObject <NSApplicationDelegate>
@property(nonatomic, strong) SPUUpdater *updater;
@end

@implementation AppDelegate

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    NSString *version = [[NSBundle mainBundle]
        objectForInfoDictionaryKey:@"CFBundleShortVersionString"];
    appendLine([NSString stringWithFormat:@"launch %@", version]);

    AutoDriver *driver = [[AutoDriver alloc] init];
    self.updater = [[SPUUpdater alloc]
        initWithHostBundle:[NSBundle mainBundle]
          applicationBundle:[NSBundle mainBundle]
                   userDriver:driver
                     delegate:nil];
    NSError *error = nil;
    [self.updater startUpdater:&error];
    if (error) {
        appendLine([NSString stringWithFormat:@"updater failed: %@",
            error.localizedDescription]);
        [NSApp terminate:nil];
        return;
    }
    appendLine(@"updater started");
    // The check a user's menu item would fire; the custom driver answers
    // it with the auto-install the sheet's Install button carries.
    dispatch_after(
        dispatch_time(DISPATCH_TIME_NOW, (int64_t)(1.5 * NSEC_PER_SEC)),
        dispatch_get_main_queue(), ^{
            [self.updater checkForUpdates];
            appendLine(@"check sent");
        });
    // v1.1 (the update) finds no newer release: it quits on its own,
    // which is how the spike observes the relaunch's landing.
    dispatch_after(
        dispatch_time(DISPATCH_TIME_NOW, (int64_t)(30 * NSEC_PER_SEC)),
        dispatch_get_main_queue(), ^{
            appendLine(@"timeout — quitting");
            [NSApp terminate:nil];
        });
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)app {
    return YES;
}

@end

int main(int argc, const char *argv[]) {
    NSApplication *app = [NSApplication sharedApplication];
    [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
    [app setDelegate:[[AppDelegate alloc] init]];
    [app run];
    return 0;
}
