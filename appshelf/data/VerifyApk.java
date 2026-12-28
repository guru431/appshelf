import com.android.apksig.ApkVerifier;
import java.io.File;
import java.security.MessageDigest;
import java.security.cert.X509Certificate;

// The protocol contains only integers, booleans and DER digests. Never print subjects or warnings.
class VerifyApk {
    static String digest(X509Certificate certificate) throws Exception {
        byte[] bytes = MessageDigest.getInstance("SHA-256").digest(certificate.getEncoded());
        StringBuilder hex = new StringBuilder();
        for (byte b : bytes) hex.append(String.format("%02x", b & 255));
        return hex.toString();
    }

    public static void main(String[] args) throws Exception {
        var result = new ApkVerifier.Builder(new File(args[0])).build().verify();
        if (!result.isVerified()) System.exit(1);
        var signers = new java.util.ArrayList<>(result.getV3SchemeSigners());
        signers.addAll(result.getV31SchemeSigners());
        if (signers.isEmpty()) {
            for (var cert : result.getSignerCertificates())
                System.out.println("signer 1 2147483647 " + digest(cert));
        } else {
            for (var signer : signers)
                System.out.println("signer " + signer.getMinSdkVersion() + " " + signer.getMaxSdkVersion()
                    + " " + digest(signer.getCertificate()));
        }
        var lineage = result.getSigningCertificateLineage();
        if (lineage != null)
            for (var cert : lineage.getCertificatesInLineage())
                System.out.println("ancestor " + lineage.getSignerCapabilities(cert).hasInstalledData()
                    + " " + digest(cert));
    }
}
