# Keep JavascriptInterface bridge methods
-keepclassmembers class org.muselatch.approver.MainActivity$ApproverJsBridge {
    @android.webkit.JavascriptInterface <methods>;
}
