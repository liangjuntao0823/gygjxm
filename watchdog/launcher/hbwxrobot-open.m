#import <Foundation/Foundation.h>
#import <objc/message.h>

typedef id (*SendId)(id, SEL);
typedef BOOL (*SendBoolId)(id, SEL, id);

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc < 2) return 2;
        NSString *bundleID = [NSString stringWithUTF8String:argv[1]];
        if (!bundleID.length) return 2;

        Class workspaceClass = objc_getClass("LSApplicationWorkspace");
        if (!workspaceClass) return 3;
        id workspace = ((SendId)objc_msgSend)((id)workspaceClass, sel_registerName("defaultWorkspace"));
        if (!workspace) return 3;
        BOOL ok = ((SendBoolId)objc_msgSend)(workspace,
                    sel_registerName("openApplicationWithBundleID:"), bundleID);
        return ok ? 0 : 4;
    }
}
