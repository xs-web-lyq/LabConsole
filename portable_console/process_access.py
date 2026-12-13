"""Permit standard clients to verify this service's executable path, nothing more."""
def allow_path_query():
    import win32api
    import win32security as security
    process=win32api.GetCurrentProcess()
    descriptor=security.GetSecurityInfo(process,security.SE_KERNEL_OBJECT,security.DACL_SECURITY_INFORMATION)
    acl=descriptor.GetSecurityDescriptorDacl()
    if acl is None:
        return
    authenticated=security.CreateWellKnownSid(security.WinAuthenticatedUserSid,None)
    for index in range(acl.GetAceCount()):
        entry=acl.GetAce(index)
        if entry[0][0]==security.ACCESS_ALLOWED_ACE_TYPE and entry[2]==authenticated and entry[1]&0x1000:
            return
    acl.AddAccessAllowedAceEx(security.ACL_REVISION,0,0x1000,authenticated)
    security.SetSecurityInfo(process,security.SE_KERNEL_OBJECT,security.DACL_SECURITY_INFORMATION,None,None,acl,None)
