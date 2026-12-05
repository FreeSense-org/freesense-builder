"""Exercise the independent node, Fleet controller, inventory and approval grants in Chromium."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0
from xml.etree import ElementTree
from browser_shell import sign_out, menu_link, fill_api_key
from playwright.sync_api import expect
import json


def exercise_fleet_controller(page,origin,credential,container,docker,evidence=None):
    prefix='/check/prefix/'
    cli=['php',prefix+'sbin/freesense-config']
    snapshot=docker('exec',container,*cli,'backup')
    docker('exec',container,'cp','-R','/optional/sysutils/FreeSense-pkg-Fleet/files/usr/local/.',prefix)
    private=r'''
    require '/check/prefix/FreeSense/autoload.php';
    $store=new FreeSense\Config\ConfigurationStore('/check/config');
    $ep=FreeSense\Packages\Fleet\ControllerEndpoint::propose($store->document(),'192.0.2.2',9443);
    $vault=new FreeSense\Packages\Fleet\ControllerVault('/check/config');
    $catalog=new FreeSense\Packages\Fleet\ControllerCatalog($vault);
    $pin=bin2hex(random_bytes(32));$server=new FreeSense\Packages\Fleet\EnrollmentServer($vault,$ep,$pin);
    $out=[];
    foreach (['Office monitor','Branch monitor'] as $label) {
      $export=$catalog->invite($ep,$pin,$label,1);
      $seed=FreeSense\Fleet\FactorySeed::parse(file_get_contents($export['seed']),time());
      $out[]=$seed->withInvitation(function($id,$token,$record) use($seed,$pin,$server,$label) {
        $auth='Bearer '.$token; $now=time();$peer='192.0.2.2';
        [$ok,$reply]=$server->handle('POST','/fleet/join/begin',$auth,['token_id'=>$id],$peer,$now);
        if ($ok!==200) exit(1);
        $ch=base64_decode($reply['challenge']);$nonce=random_bytes(32);$pub=random_bytes(32);
        $material=FreeSense\Fleet\JoinProof::material($seed,$record,null);
        [$ok]=$server->handle('POST','/fleet/join/enroll',$auth,['token_id'=>$id,'nonce'=>base64_encode($nonce),'node_wg_pub'=>base64_encode($pub),
          'proof'=>FreeSense\Fleet\JoinProof::exchange($material,$ch,$nonce,$id,$pub,$pin),'inventory'=>['hostname'=>'test-monitor']],$peer,$now);
        if ($ok!==200) exit(2);
        return FreeSense\Fleet\JoinProof::code($pub,base64_decode($reply['controller_wg_pub']),$ch,$nonce);
      });
    }
    echo json_encode($out);
    '''
    answers=json.loads(docker('exec',container,'php','-r',private))
    auth={'Authorization':'Bearer '+credential}
    controller=origin+'/api/v1/packages/fleet-controller'; dashboard=origin+'/api/v1/packages/fleet-dashboard'
    def login(grant,scope):
        doc=ElementTree.fromstring(snapshot)
        user=doc.find('./system/user')
        for n in user.findall('priv'):user.remove(n)
        for g in ('page-system-restapi-keys',grant):ElementTree.SubElement(user,'priv').text=g
        doc.find('./restapi/apitoken/scopes').text=scope
        docker('exec','-i',container,*cli,'restore',input=ElementTree.tostring(doc))
        page.goto(origin+'/packages');fill_api_key(page, credential)
        page.get_by_role('button',name='Sign in',exact=True).click();expect(page.locator('#workspace')).to_be_visible()
    def signout():sign_out(page)
    try:
        login('page-system-fleet','packages.fleet-controller:write')
        assert page.request.get(controller,headers=auth).status==403
        signout()
        login('page-status-fleet-display','packages.fleet-display:read')
        assert page.request.get(dashboard,headers=auth).status==403
        assert page.request.get(controller,headers=auth).status==403
        wall=page.request.get(origin+'/api/v1/packages/fleet-display',headers=auth).json()['data']
        assert set(wall['values'])=={'counts','at','lastPoll'} and wall['operations']==[]
        menu_link(page,'Status','Status: Fleet wall display').click()
        expect(page.get_by_role('heading',name='Fleet health',exact=True)).to_be_visible()
        signout()
        login('page-status-fleet-dashboard','packages.fleet-dashboard:read')
        expect(page.get_by_role('link',name='System: FreeSense Fleet',exact=True)).to_have_count(0)
        menu_link(page,'Status','Status: FreeSense Fleet').click()
        expect(page.get_by_text('No enrolled firewalls.',exact=True)).to_be_visible()
        data=page.request.get(dashboard,headers=auth).json()['data']['values']
        assert set(data)=={'nodes','revision','versions'} and page.request.get(controller,headers=auth).status==403
        page.get_by_role('combobox',name='Status',exact=True).select_option('pending')
        page.get_by_role('combobox',name='Sort by',exact=True).select_option('version')
        assert 'state=pending' in page.url and 'sort=version' in page.url
        page.reload()
        expect(page.get_by_role('combobox',name='Sort by',exact=True)).to_have_value('version')
        page.get_by_role('button',name='Clear filters',exact=True).click()
        assert 'state=' not in page.url and 'sort=' not in page.url
        groups=origin+'/api/v1/packages/fleet-groups'
        connections=origin+'/api/v1/packages/fleet-connections'
        templates=origin+'/api/v1/packages/fleet-templates'
        backups=origin+'/api/v1/packages/fleet-backups'
        activity=origin+'/api/v1/packages/fleet-activity'
        assert page.request.get(activity,headers=auth).status==403
        assert page.request.get(templates,headers=auth).status==403
        assert page.request.get(connections,headers=auth).status==403
        assert page.request.get(groups,headers=auth).status==403
        signout()
        login('page-system-fleet-controller','packages.fleet-groups:read')
        assert page.request.get(connections,headers=auth).status==403
        menu_link(page,'System','System: Fleet groups').click()
        expect(page.get_by_text('No firewall groups.',exact=True)).to_be_visible()
        expect(page.get_by_role('button',name='Add group',exact=True)).to_have_count(0)
        assert page.request.get(groups,headers=auth).json()['data']['operations']==[]
        signout()
        login('page-system-fleet-controller','packages.fleet-groups:write')
        menu_link(page,'System','System: Fleet groups').click()
        page.get_by_role('button',name='Add group',exact=True).first.click()
        editor=page.get_by_role('dialog',name='Add group')
        editor.get_by_label('Name',exact=True).fill('Canary')
        editor.get_by_label('Description',exact=True).fill('First update ring')
        with page.expect_response(lambda r:r.url==groups+'/save' and r.request.method=='PUT') as response:
            editor.get_by_role('button',name='Save group').click()
        assert response.value.status==200
        expect(page.get_by_role('cell',name='Canary',exact=True)).to_be_visible()
        page.get_by_role('button',name='Edit Canary').click()
        editor=page.get_by_role('dialog',name='Edit Canary')
        expect(editor.get_by_label('Description',exact=True)).to_have_value('First update ring')
        editor.get_by_role('button',name='Cancel').click()
        page.once('dialog',lambda prompt:prompt.accept())
        with page.expect_response(lambda r:r.url==groups+'/delete' and r.request.method=='PUT') as response:
            page.get_by_role('button',name='Delete Canary').click()
        assert response.value.status==200
        expect(page.get_by_text('No firewall groups.',exact=True)).to_be_visible()
        signout()
        login('page-system-fleet-controller','packages.fleet-connections:read')
        menu_link(page,'System','System: Fleet connections').click()
        expect(page.get_by_text('No enrolled firewalls.',exact=True)).to_be_visible()
        assert page.request.get(connections,headers=auth).json()['data']['operations']==[]
        assert page.request.get(groups,headers=auth).status==403
        signout()
        # The signed enrollment exchange is exercised above and below. Add a public monitor record for the path editor.
        docker('exec',container,'php','-r',r"""
            require '/check/prefix/FreeSense/autoload.php';
            $vault=new FreeSense\Packages\Fleet\ControllerVault('/check/config');
            $vault->transaction(static function(array &$db):void {
                $id='node-0000000000000001';
                $db['nodes'][$id]=['node'=>$id,'label'=>'Path monitor','hostname'=>'path-monitor','joined'=>time(),
                    'host'=>256,'fingerprint'=>bin2hex(random_bytes(32))];
            });""")
        login('page-system-fleet-controller','packages.fleet-connections:write')
        menu_link(page,'System','System: Fleet connections').click()
        methods={'cloudflare':'Cloudflare Access TCP','direct':'Direct TLS','tailscale':'Tailscale','wireguard':'WireGuard overlay'}
        for method, label in methods.items():
            page.get_by_role('button',name='Edit Path monitor',exact=True).click()
            dialog=page.get_by_role('dialog',name='Connection for Path monitor')
            dialog.get_by_label('Connection method',exact=True).select_option(method)
            if method=='cloudflare':
                dialog.get_by_label('Local Access TCP port',exact=True).fill('19000')
            elif method in ('direct','tailscale'):
                dialog.get_by_label('Node IPv4 address',exact=True).fill('192.0.2.2' if method=='direct' else '100.64.0.2')
            with page.expect_response(lambda r:r.url==connections+'/save' and r.request.method=='PUT') as response:
                dialog.get_by_role('button',name='Save connection').click()
            assert response.value.status==200
            expect(page.get_by_role('cell',name=label,exact=True)).to_be_visible()
        docker('exec',container,'php','-r',r"""
            require '/check/prefix/FreeSense/autoload.php';
            (new FreeSense\Packages\Fleet\ControllerVault('/check/config'))->transaction(
                static function(array &$db):void {unset($db['nodes']['node-0000000000000001']);});""")
        signout()
        login('page-system-fleet-controller','packages.fleet-templates:read')
        menu_link(page,'System','System: Fleet templates').click()
        expect(page.get_by_text('No DNS templates.',exact=True)).to_be_visible()
        expect(page.get_by_role('button',name='Add DNS template',exact=True)).to_have_count(0)
        assert page.request.get(templates,headers=auth).json()['data']['operations']==[]
        signout()
        login('page-system-fleet-controller','packages.fleet-templates:write')
        menu_link(page,'System','System: Fleet templates').click()
        page.get_by_role('button',name='Add DNS template',exact=True).first.click()
        editor=page.get_by_role('dialog',name='Add DNS template')
        editor.get_by_label('Name',exact=True).fill('Retail DNS')
        servers=editor.get_by_role('group',name='DNS servers',exact=True)
        servers.get_by_role('button',name='Add item').click()
        servers.get_by_role('textbox').fill('192.0.2.10')
        editor.get_by_label('All firewalls',exact=True).check()
        with page.expect_response(lambda r:r.url==templates+'/dns/save' and r.request.method=='PUT') as response:
            editor.get_by_role('button',name='Save DNS template').click()
        assert response.value.status==200
        expect(page.get_by_role('cell',name='Retail DNS',exact=True)).to_be_visible()
        page.get_by_role('link',name='Retail DNS',exact=True).click()
        expect(page.get_by_text('No managed firewalls.',exact=True)).to_be_visible()
        page.reload()
        expect(page.get_by_text('No managed firewalls.',exact=True)).to_be_visible()
        assert page.request.get(page.url+'&unknown=1',headers=auth).status==400
        page.get_by_role('link',name='All templates',exact=True).click()
        page.once('dialog',lambda prompt:prompt.accept())
        with page.expect_response(lambda r:r.url==templates+'/dns/delete' and r.request.method=='PUT') as response:
            page.get_by_role('button',name='Delete Retail DNS').click()
        assert response.value.status==200
        page.get_by_role('link',name='Time templates',exact=True).click()
        page.get_by_role('button',name='Add time template',exact=True).first.click()
        editor=page.get_by_role('dialog',name='Add time template')
        editor.get_by_label('Name',exact=True).fill('Retail clocks')
        editor.get_by_label('Time zone',exact=True).select_option('Europe/Copenhagen')
        hosts=editor.get_by_role('group',name='Time servers',exact=True)
        hosts.get_by_role('button',name='Add item').click()
        hosts.get_by_role('textbox').fill('ntp.example.test')
        editor.get_by_label('All firewalls',exact=True).check()
        with page.expect_response(lambda r:r.url==templates+'/time/save' and r.request.method=='PUT') as response:
            editor.get_by_role('button',name='Save time template').click()
        assert response.value.status==200
        page.get_by_role('link',name='Retail clocks',exact=True).click()
        page.reload()
        expect(page.get_by_role('heading',name='Retail clocks',exact=True)).to_be_visible()
        assert 'kind=time' in page.url and 'template=' in page.url
        page.get_by_role('link',name='All templates',exact=True).click()
        page.once('dialog',lambda prompt:prompt.accept())
        with page.expect_response(lambda r:r.url==templates+'/time/delete' and r.request.method=='PUT') as response:
            page.get_by_role('button',name='Delete Retail clocks').click()
        assert response.value.status==200
        signout()
        login('page-status-fleet-dashboard','packages.fleet-activity:read')
        menu_link(page,'Status','Status: Fleet activity').click()
        expect(page.get_by_role('cell',name='DNS template deleted',exact=True)).to_be_visible()
        expect(page.get_by_role('cell',name='Group created',exact=True)).to_be_visible()
        activity_data=page.request.get(activity,headers=auth).json()['data']
        assert activity_data['operations']==[] and len(activity_data['values']['events'])>=4
        assert all(set(event)=={'action','time','subject','template','result','attention'} for event in activity_data['values']['events'])
        signout()
        login('page-system-fleet-backups','packages.fleet-backups:read')
        menu_link(page,'System','System: Fleet backups').click()
        expect(page.get_by_text('No archived configurations.',exact=True)).to_be_visible()
        assert 'download' not in page.request.get(backups,headers=auth).json()['data']
        assert page.request.get(backups+'/files/download?filename=config-test.xml',headers=auth).status==403
        assert page.request.get(backups+'?first=config-test.xml&second=config-earlier.xml',headers=auth).status==403
        assert page.request.get(backups+'?preview=config-test.xml&node=node-0123456789abcdef',headers=auth).status==403
        signout()
        login('page-system-fleet-controller','packages.fleet-controller:read')
        menu_link(page,'System','System: FreeSense Fleet').click()
        expect(page.get_by_role('heading',name='Pending approvals')).to_be_visible()
        expect(page.get_by_role('button',name='Approve monitor')).to_have_count(0)
        page.get_by_label('View',exact=True).select_option('guide')
        expect(page.get_by_role('navigation',name='Controller setup steps')).to_be_visible()
        expect(page.get_by_role('button',name='Save settings',exact=True)).to_have_count(0)
        expect(page.get_by_role('button',name='Apply listener',exact=True)).to_have_count(0)
        detail=page.request.get(controller,headers=auth).json()['data']
        assert detail['operations']==[] and len(detail['values']['requests'])==2
        assert not any('code' in row for row in detail['values']['requests'])
        signout()
        login('page-system-fleet-controller','packages.fleet-controller:write')
        menu_link(page,'System','System: FreeSense Fleet').click()
        page.get_by_label('View',exact=True).select_option('guide')
        guide=page.get_by_role('navigation',name='Controller setup steps')
        expect(guide.locator('[aria-current=step]')).to_have_text('Configure listener')
        page.get_by_label('Enable enrollment listener',exact=True).check()
        page.get_by_role('textbox',name='Allowed LAN IPv4 addresses (comma-separated)',exact=True).fill('192.0.2.2')
        page.get_by_label('Enable Fleet WireGuard tunnel',exact=True).check()
        with page.expect_response(lambda r:r.url==controller+'/settings' and r.request.method=='PUT') as response:
            page.get_by_role('button',name='Save settings',exact=True).click()
        assert response.value.status==200
        expect(guide.locator('[aria-current=step]')).to_have_text('Confirm firewall rules')
        expect(page.get_by_role('cell',name='TCP',exact=True)).to_be_visible()
        expect(page.get_by_role('cell',name='UDP',exact=True)).to_be_visible()
        page.reload()
        expect(page.get_by_role('button',name='Apply listener',exact=True)).to_be_visible()
        page.get_by_label('View',exact=True).select_option('approvals')
        pending=page.locator('[data-fs-record-list]').filter(has=page.get_by_role('heading',name='Pending approvals'))
        row=pending.get_by_role('row').filter(has=page.get_by_role('cell',name='Office monitor',exact=True))
        row.get_by_role('button',name='Review Office monitor',exact=True).click()
        dialog=page.get_by_role('dialog')
        code=dialog.get_by_label('Comparison number');submit=dialog.get_by_role('button',name='Approve monitor')
        code.fill('abc');submit.click()
        expect(code).to_have_attribute('aria-invalid','true')
        wrong='000001' if answers[0]=='000000' else '000000'
        code.fill(wrong)
        with page.expect_response(lambda r:r.url==controller+'/approve' and r.request.method=='PUT') as response:submit.click()
        assert response.value.status==422 and 'code' in response.value.json()['error']['fields']
        code.fill(answers[0])
        with page.expect_response(lambda r:r.url==controller+'/approve' and r.request.method=='PUT') as response:submit.click()
        assert response.value.status==200
        expect(row.get_by_role('cell',name='approved',exact=True)).to_be_visible()
        other=pending.get_by_role('row').filter(has=page.get_by_role('cell',name='Branch monitor',exact=True))
        page.once('dialog',lambda prompt:prompt.accept())
        with page.expect_response(lambda r:r.url==controller+'/reject' and r.request.method=='PUT') as response:
            other.get_by_role('button',name='Reject request').click()
        assert response.value.status==200
        expect(other).to_have_count(0)
        assert 'fsk_' not in page.locator('main').inner_text() and all(answer not in page.locator('main').inner_text() for answer in answers)
        if evidence:page.screenshot(path=str(evidence/'fleet-controller.png'))
        signout()
        login('page-system-fleet-controller','packages.fleet-users:write')
        docker('exec',container,'php','-r',r'''
            require '/check/prefix/FreeSense/autoload.php';
            (new FreeSense\Packages\Fleet\ControllerVault('/check/config'))->transaction(static function(array &$db):void {
                $id='node-0000000000000002';
                $db['nodes'][$id]=['node'=>$id,'label'=>'Account fixture','hostname'=>'account-fixture','host'=>258,'fingerprint'=>bin2hex(random_bytes(32)),'joined'=>time(),'role'=>'managed','userReview'=>[
                    'desired'=>['name'=>'fleet-user-probe','description'=>'Support','disabled'=>false],
                    'current'=>null,'result'=>'Unclaimed','expires'=>time()+300,'approval'=>bin2hex(random_bytes(16))]];
                $db['groups'][999]=['id'=>999,'name'=>'Account group fixture','description'=>'','color'=>'1','members'=>[$id]];
            });''')
        page.goto(origin+'/system/fleet/users')
        apply=page.get_by_role('button',name='Apply account on Account fixture')
        apply.focus();page.keyboard.press('Enter')
        editor=page.get_by_role('dialog',name='Apply reviewed account')
        expect(editor.get_by_label('Initial password',exact=True)).to_be_visible()
        editor.get_by_role('button',name='Cancel',exact=True).click()
        expect(editor).to_have_count(0)
        page.get_by_role('link',name='Group comparisons',exact=True).click()
        page.get_by_role('link',name='Account group fixture',exact=True).click()
        expect(page.get_by_role('cell',name='Not compared',exact=True)).to_be_visible()
        page.get_by_role('button',name='Compare firewall group',exact=True).click()
        expect(page.get_by_role('dialog').get_by_label('Account name',exact=True)).to_be_visible()
        page.get_by_role('dialog').get_by_role('button',name='Cancel',exact=True).click()
        signout()
        login('page-system-fleet-factory','packages.fleet-factory:write')
        docker('exec',container,'php','-r',r'''
            require '/check/prefix/FreeSense/autoload.php';
            (new FreeSense\Config\ConfigurationStore('/check/config'))->editDocument(static function(DOMDocument $d):void {
                FreeSense\Packages\Fleet\ControllerEndpoint::save($d,FreeSense\Packages\Fleet\ControllerEndpoint::revision($d),true,'192.0.2.2,192.0.2.3',9443);
            });''')
        page.goto(origin+'/system/fleet/factory')
        page.get_by_role('button',name='Create Factory batch',exact=True).first.click()
        editor=page.get_by_role('dialog',name='Create Factory batch')
        editor.get_by_label('Batch name',exact=True).fill('North branches')
        editor.locator('input[type=file]').set_input_files({'name':'devices.csv','mimeType':'text/csv',
            'buffer':b'label,peer,serial,instance\nOslo branch,192.0.2.2,,oslo\nAarhus branch,192.0.2.3,,aarhus\n'})
        editor.get_by_role('button',name='Preview batch').click()
        editor=page.get_by_role('dialog',name='Create reviewed batch')
        expect(editor.get_by_role('cell',name='Aarhus branch')).to_be_visible()
        editor.get_by_role('button',name='Create reviewed batch').click()
        expect(page.get_by_role('cell',name='North branches')).to_have_count(2)
        assert not any(token in page.locator('main').inner_text() for token in ('FLT-','fleet/join#'))

    finally:
        docker('exec','-i',container,*cli,'restore',input=snapshot)
        docker('exec',container,'php','-r',r'''
            require '/check/prefix/FreeSense/autoload.php';
            (new FreeSense\Packages\Fleet\ControllerVault('/check/config'))->transaction(static function(array &$db):void {
                unset($db['nodes']['node-0000000000000002'],$db['groups'][999]);
                foreach ($db['invitations'] as $id=>$row) if (($row['batch'] ?? '')==='North branches') unset($db['invitations'][$id]);
            }); $vault=new FreeSense\Packages\Fleet\ControllerVault('/check/config');
            $vault->inspect(static fn(array $db)=>FreeSense\Packages\Fleet\FactoryExport::prune($vault,$db,time()));''')

